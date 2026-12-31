"""
Abstract interface for media servers (Jellyfin, Plex) and the data types they share
with the scheduler.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpx


class ProviderError(Exception):
    """A media server request failed. The message is safe to show in the UI."""


class NotFoundError(ProviderError):
    """The media server answered, but it does not have the requested item."""


class PlaybackError(ProviderError):
    """The player rejected, or never received, a playback command."""


@dataclass(slots=True)
class PlaybackState:
    """
    What the TV player is doing right now.

    ``unknown`` means the media server could not be asked. It must never be treated
    as "stopped": a network blip is not the end of a movie.
    """

    state: str  # "playing" | "buffering" | "paused" | "idle" | "unknown"
    item_id: str | None = None
    title: str | None = None
    position_seconds: int | None = None
    duration_seconds: int | None = None
    session_id: str | None = None

    @property
    def is_active(self) -> bool:
        return self.state in ("playing", "buffering")

    @property
    def remaining_seconds(self) -> int | None:
        if self.duration_seconds is None or self.position_seconds is None:
            return None
        return max(0, self.duration_seconds - self.position_seconds)

    @property
    def progress(self) -> float | None:
        if not self.duration_seconds or self.position_seconds is None:
            return None
        return min(1.0, self.position_seconds / self.duration_seconds)

    @property
    def at_end(self) -> bool:
        """Within the last moments of the item (a player parked on its final frame)."""
        remaining = self.remaining_seconds
        return bool(self.duration_seconds) and remaining is not None and remaining <= 30


class BaseMediaProvider(ABC):
    """Abstract interface for a media server (Jellyfin, Plex, etc.)."""

    name: str = "media server"  # Human-readable: "Jellyfin" | "Plex"

    @abstractmethod
    async def test_connection(self) -> dict:
        """Test connectivity. Returns dict with 'connected' bool and optional 'error'."""

    @abstractmethod
    async def search_media(
        self,
        query: str | None = None,
        media_type: str = "Movie,Series",
        category: str | None = None,
        genres: str | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        """All matching items, sorted by name. Raises ProviderError on failure."""

    @abstractmethod
    async def get_seasons(self, series_id: str) -> list[dict]:
        """Get seasons for a TV series. Raises ProviderError on failure."""

    @abstractmethod
    async def get_episodes(self, series_id: str, season_id: str) -> list[dict]:
        """Get episodes for a season. Raises ProviderError on failure."""

    @abstractmethod
    async def get_sessions(self) -> list[dict]:
        """Get all player sessions. Raises ProviderError on failure."""

    @abstractmethod
    async def find_tv_session(self) -> dict | None:
        """
        The session belonging to the configured TV, or None.
        Never falls back to an unrelated device (phone, browser, someone else's player).
        """

    @abstractmethod
    async def wait_for_tv_session(self, timeout: float = 45.0, interval: float = 2.5) -> dict | None:
        """Poll until the TV's player can accept commands, or return None on timeout."""

    @abstractmethod
    async def play_on_session(
        self,
        session_id: str,
        item_ids: list[str],
        audio_language: str | None = None,
        subtitle_enabled: bool | None = None,
        subtitle_language: str | None = None,
    ) -> bool:
        """Start playback. Returns True once accepted, raises PlaybackError otherwise."""

    @abstractmethod
    async def stop_session(self, session_id: str) -> bool:
        """Stop playback on the session. Returns False (never raises) if it could not."""

    @abstractmethod
    async def get_playback_state(self, session_id: str) -> PlaybackState:
        """Current player state. Never raises: failures return state='unknown'."""

    @abstractmethod
    async def get_items_runtime(self, item_ids: list[str]) -> dict[str, int | None]:
        """
        Runtime in seconds per item. An item missing from the library is absent from the
        result; an item whose runtime is not known maps to None.
        Raises ProviderError only if the server itself cannot be reached.
        """

    @abstractmethod
    async def list_tv_candidates(self) -> list[dict]:
        """
        TV-like devices the server has seen, as {"name", "ip", "client"}.
        Used to suggest a new address when the TV's IP changes. Never raises.
        """

    @abstractmethod
    def get_image_url(self, item_id: str, image_tag: str | None = None, max_width: int = 300) -> str:
        """URL for an item's primary image. Must not contain credentials."""

    @abstractmethod
    def get_image_headers(self) -> dict[str, str]:
        """Request headers needed to fetch get_image_url()."""


class HTTPMediaProvider(BaseMediaProvider):
    """Request handling shared by the providers, which are all JSON over HTTP."""

    base_url: str = ""
    credential_name: str = "API key"

    @property
    @abstractmethod
    def auth_headers(self) -> dict[str, str]:
        """Headers that authenticate a JSON request."""

    async def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> httpx.Response:
        """
        Send one request to the media server. Raises ProviderError when the server cannot
        be reached or rejects our credentials; any other status is left to the caller.
        """
        if client is None:
            async with httpx.AsyncClient(timeout=timeout) as own_client:
                return await self._request(method, path, params, headers, client=own_client)
        if not self.base_url:
            raise ProviderError(f"The {self.name} server URL is not configured")
        try:
            resp = await client.request(
                method, f"{self.base_url}{path}", params=params, headers=headers or self.auth_headers
            )
        except httpx.TimeoutException as e:
            raise ProviderError(f"{self.name} did not answer in time") from e
        except httpx.ConnectError as e:
            raise ProviderError(f"Could not connect to {self.name} at {self.base_url}") from e
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            raise ProviderError(f"The request to {self.name} failed ({type(e).__name__})") from e
        if resp.status_code in (401, 403):
            raise ProviderError(f"{self.name} rejected the {self.credential_name}")
        return resp

    async def _get_json(
        self,
        path: str,
        params: dict | None = None,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> Any:
        """GET and decode JSON. Error pages are HTML, so the body is never trusted to parse."""
        resp = await self._request("GET", path, params, timeout=timeout, client=client)
        if resp.status_code == 404:
            raise NotFoundError(f"{self.name} no longer has this item")
        if resp.status_code != 200:
            raise ProviderError(f"{self.name} returned HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as e:
            raise ProviderError(f"{self.name} sent a response that could not be read") from e

    async def _poll_for_tv(
        self,
        locate: Callable[[], Awaitable[tuple[dict | None, bool]]],
        timeout: float,
        interval: float,
        grace: float = 12.0,
    ) -> dict | None:
        """
        Poll ``locate``, which returns (session, certain). A certain match is returned at
        once; a doubtful one only after ``grace`` seconds, so that another TV that happens
        to be connected does not win while the right one is still starting its app.
        """
        started = time.monotonic()
        slept = 0.0
        while True:
            session, certain = await locate()
            waited = max(slept, time.monotonic() - started)
            if waited >= timeout or (session and (certain or waited >= grace)):
                return session
            pause = min(interval, timeout - waited)
            await asyncio.sleep(pause)
            slept += pause


# ISO 639-1, both 639-2 forms and the English name: servers and saved schedules mix them.
_LANGUAGES = (
    {"en", "eng", "english"},
    {"he", "iw", "heb", "hebrew"},
    {"ja", "jpn", "japanese"},
    {"fr", "fre", "fra", "french"},
    {"es", "spa", "spanish"},
    {"de", "ger", "deu", "german"},
    {"it", "ita", "italian"},
    {"ru", "rus", "russian"},
    {"ar", "ara", "arabic"},
    {"zh", "chi", "zho", "chinese"},
    {"ko", "kor", "korean"},
    {"pt", "por", "portuguese"},
    {"nl", "dut", "nld", "dutch"},
    {"pl", "pol", "polish"},
    {"tr", "tur", "turkish"},
    {"uk", "ukr", "ukrainian"},
    {"sv", "swe", "swedish"},
    {"hi", "hin", "hindi"},
)


def language_matches(wanted: str | None, *labels: str | None) -> bool:
    """Whether any of a track's language labels means the wanted language."""

    def base(value: str | None) -> str:
        return re.split(r"[-_ (]", (value or "").strip().lower(), maxsplit=1)[0]

    target = base(wanted)
    if not target:
        return False
    names = next((group for group in _LANGUAGES if target in group), {target})
    return any(base(label) in names for label in labels)


@dataclass(slots=True)
class SubtitleTrack:
    """The parts of a provider's subtitle stream that matter for choosing one."""

    id: int
    languages: tuple[str | None, ...]
    is_default: bool = False
    is_forced: bool = False


def choose_subtitle(tracks: list[SubtitleTrack], language: str | None) -> int | None:
    """
    Pick a subtitle track: the wanted language, or without one the default/first track.
    Forced tracks only cover foreign dialogue, so they are the last resort.
    """
    if language:
        tracks = [t for t in tracks if language_matches(language, *t.languages)]
    best = min(tracks, key=lambda t: (t.is_forced, not t.is_default), default=None)
    return best.id if best else None


def matches_by_name(wanted: str, sessions: Iterable[dict]) -> list[dict]:
    """
    Sessions whose device_name is the wanted name, or else contains it / is contained in it.
    Empty and very short names never match partially: "" is a substring of everything.
    """
    wanted = (wanted or "").strip().lower()
    named = [(s, (s.get("device_name") or "").strip().lower()) for s in sessions]
    exact = [s for s, name in named if wanted and name == wanted]
    if exact:
        return exact
    return [
        s for s, name in named
        if min(len(wanted), len(name)) >= 3 and (wanted in name or name in wanted)
    ]


_NOT_A_TV = re.compile(
    r"\bweb\b|mobile|\bios\b|iphone|ipad|plexamp|finamp|findroid|streamyfin|^jellyfin android$", re.I
)
_TV_HINT = re.compile(
    r"\btv\b|android ?tv|fire ?tv|tizen|webos|roku|bravia|chromecast|shield|for samsung|for lg", re.I
)


def is_browser_or_phone(client: str | None) -> bool:
    return bool(_NOT_A_TV.search((client or "").strip()))


def looks_like_tv(client: str | None, device_name: str | None) -> bool:
    return not is_browser_or_phone(client) and bool(_TV_HINT.search(f"{client or ''} {device_name or ''}"))


def private_ipv4(endpoint: str | None) -> str | None:
    """The LAN IPv4 address in "ip", "ip:port" or an IPv4-mapped IPv6 form, else None."""
    text = (endpoint or "").strip()
    match = re.fullmatch(r"\[(.+)\](?::\d+)?", text) or re.fullmatch(r"([\d.]+)(?::\d+)?", text)
    try:
        ip = ipaddress.ip_address(match.group(1) if match else text)
    except ValueError:
        return None
    if ip.version == 6:
        ip = ip.ipv4_mapped
    if ip is None or not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        return None
    return str(ip)
