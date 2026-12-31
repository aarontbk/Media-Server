"""
Plex Media Server client implementing BaseMediaProvider.
Supports library browsing, session discovery, and remote playback via Plex Companion Protocol.
"""
import asyncio
import html
import itertools
import logging
import re
import time
from urllib.parse import quote, quote_plus

import httpx

from app.media_provider import (
    HTTPMediaProvider,
    NotFoundError,
    PlaybackError,
    PlaybackState,
    ProviderError,
    SubtitleTrack,
    choose_subtitle,
    is_browser_or_phone,
    language_matches,
    looks_like_tv,
    matches_by_name,
    private_ipv4,
)
from app.tv_controller import is_valid_host

logger = logging.getLogger(__name__)

# httpx logs full request URLs at INFO, and playMedia has to carry a token in its URL.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Plex Companion headers sent with all requests
_PLEX_HEADERS = {
    "X-Plex-Client-Identifier": "media-scheduler",
    "X-Plex-Product": "Media Scheduler",
    "X-Plex-Version": "1.0",
    "Accept": "application/json",
}

_COMPANION_PORT = 32500

# Session id for a player that answers on the network but does not say who it is
_UNIDENTIFIED_PLAYER = "tv-plex-player"

# Players ignore a command whose commandID is lower than the last one they saw from the same
# controller. Clients are created per request, so the count is shared and starts at the clock.
_command_ids = itertools.count(int(time.time()))

_SECTION_TYPES = {"movie": ("movie", 1), "series": ("show", 2), "show": ("show", 2)}

_RATING_KEY = re.compile(r"[0-9]+")
_ARTWORK_PATH = re.compile(r"/library/(?:metadata|collections)/[0-9]+/(?:thumb|art|banner|poster)(?:/[0-9]+)?")
_PLAYER_IDENTITY = re.compile(r'\b(machineIdentifier|title|product|deviceClass)"?\s*[=:]\s*"([^"]*)"')
_COMPANION_ERROR = re.compile(r'<Response\b[^>]*\bcode="([45]\d\d)"')

_PAGE_SIZE = 200
_STATE_RANK = {"playing": 3, "buffering": 2, "paused": 1}


def _entries(container: dict, key: str = "Metadata") -> list[dict]:
    return [entry for entry in container.get(key) or [] if isinstance(entry, dict)]


def _seconds(milliseconds) -> int | None:
    try:
        return int(milliseconds) // 1000
    except (TypeError, ValueError):
        return None


def _minutes(milliseconds) -> int | None:
    seconds = _seconds(milliseconds)
    return seconds // 60 if seconds else None


def _player_state(item: dict) -> str:
    return ((item.get("Player") or {}).get("state") or "").lower()


class PlexClient(HTTPMediaProvider):
    """Client for interacting with Plex Media Server and Plex Companion Protocol."""

    name = "Plex"
    credential_name = "token"

    def __init__(
        self,
        base_url: str = "",
        token: str = "",
        player_ip: str = "",
        player_machine_id: str = "",
        tv_device_name: str = "",
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.token = (token or "").strip()
        self.player_ip = (player_ip or "").strip()  # IP of the Plex player on LAN
        self.player_machine_id = (player_machine_id or "").strip()  # Plex machine identifier of the player
        self.tv_device_name = tv_device_name or ""
        self._server_id: str = ""

    @property
    def auth_headers(self) -> dict[str, str]:
        return {**_PLEX_HEADERS, "X-Plex-Token": self.token}

    async def _container(
        self, path: str, params: dict | None = None, timeout: float = 10.0, client: httpx.AsyncClient | None = None
    ) -> dict:
        """GET a PMS endpoint and return its MediaContainer. Raises ProviderError."""
        data = await self._get_json(path, params, timeout, client)
        container = data.get("MediaContainer") if isinstance(data, dict) else None
        if not isinstance(container, dict):
            raise ProviderError("Plex sent a response that could not be read")
        return container

    # -------------------------------------------------------------------------
    # Connection test
    # -------------------------------------------------------------------------
    async def test_connection(self) -> dict:
        if not self.base_url or not self.token:
            return {"connected": False, "error": "Plex server URL or token is missing"}
        try:
            server = await self._container("/", timeout=3)
            libraries = await self._get_library_sections()
        except ProviderError as e:
            return {"connected": False, "error": str(e)}
        return {
            "connected": True,
            "server_name": server.get("friendlyName") or "Plex Media Server",
            "version": server.get("version") or "Unknown",
            "libraries": libraries,
        }

    async def _get_server_machine_id(self) -> str:
        """Fetch and cache the Plex Media Server's machineIdentifier."""
        if not self._server_id:
            self._server_id = (await self._container("/identity", timeout=5)).get("machineIdentifier") or ""
        if not self._server_id:
            raise ProviderError("Plex did not report its server identifier")
        return self._server_id

    async def _get_delegation_token(self) -> str:
        """Fetch a transient delegation token from PMS for companion playback."""
        try:
            container = await self._container("/security/token", {"type": "delegation", "scope": "all"}, timeout=5)
        except ProviderError as e:
            logger.debug(f"Plex: Could not fetch delegation token: {e}")
            return self.token
        return container.get("token") or self.token

    # -------------------------------------------------------------------------
    # Media search
    # -------------------------------------------------------------------------
    async def _get_library_sections(self) -> list[dict]:
        """Fetch all library sections from Plex."""
        container = await self._container("/library/sections", timeout=8)
        return [
            {"key": str(d["key"]), "title": d.get("title") or "", "type": d.get("type") or ""}
            for d in _entries(container, "Directory")
            if d.get("key")
        ]

    async def _get_all(self, path: str, params: dict, limit: int) -> list[dict]:
        """Fetch a listing page by page: PMS truncates large ones."""
        items: list[dict] = []
        while len(items) < limit:
            size = min(_PAGE_SIZE, limit - len(items))
            container = await self._container(
                path,
                {**params, "X-Plex-Container-Start": len(items), "X-Plex-Container-Size": size},
                timeout=20,
            )
            page = _entries(container)
            items += page
            total = int(container.get("totalSize") or 0)
            if not page or (len(items) >= total if total else len(page) != size):
                break
        return items

    async def _genre_keys(self, section_key: str, wanted: set[str]) -> str:
        """Comma-separated ids of the genres with these names: PMS filters by id."""
        container = await self._container(f"/library/sections/{section_key}/genre")
        return ",".join(
            str(d["key"]) for d in _entries(container, "Directory")
            if d.get("key") and (d.get("title") or "").strip().lower() in wanted
        )

    async def search_media(
        self,
        query: str | None = None,
        media_type: str = "Movie,Series",
        category: str | None = None,
        genres: str | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        """All matching items, sorted by name. Category 'anime' means an Anime library or the Anime genre."""
        query = (query or "").strip()
        anime = (category or "").strip().lower() == "anime"
        requested = [t.strip().lower() for t in (media_type or "").split(",")]
        types = dict(_SECTION_TYPES[t] for t in requested if t in _SECTION_TYPES)
        wanted_genres = {g.strip().lower() for g in re.split(r"[,|]", genres or "") if g.strip()}
        results: dict[str, dict] = {}
        unfiltered: set[str] = set()  # Sections where a match needs no genre

        for section in await self._get_library_sections():
            if section["type"] not in types:
                continue
            params: dict = {"type": types[section["type"]], "sort": "titleSort"}
            if query:
                params["title"] = query
            section_genres = wanted_genres
            if anime and not section_genres and "anime" not in section["title"].lower():
                section_genres = {"anime"}
            if section_genres:
                params["genre"] = await self._genre_keys(section["key"], section_genres)
                if not params["genre"]:
                    continue
            else:
                unfiltered.add(section["key"])
            for item in await self._get_all(f"/library/sections/{section['key']}/all", params, limit):
                self._add_item(item, results, anime)

        if query and unfiltered:
            # The title filter is a plain substring; Plex's own search also finds
            # "Spider-Man" for "spider man", and films by actor.
            for item in await self._hub_matches(query, types):
                if str(item.get("librarySectionID")) in unfiltered:
                    self._add_item(item, results, anime)

        return sorted(results.values(), key=lambda item: item["name"].casefold())[:limit]

    async def _hub_matches(self, query: str, types: dict[str, int]) -> list[dict]:
        try:
            container = await self._container("/hubs/search", {"query": query, "limit": 100})
        except ProviderError as e:
            logger.warning(f"Plex: Search hubs unavailable, using title matches only: {e}")
            return []
        return [item for hub in _entries(container, "Hub") if hub.get("type") in types for item in _entries(hub)]

    @staticmethod
    def _add_item(item: dict, results: dict[str, dict], anime: bool) -> None:
        """Parse a Plex metadata item into our standard format."""
        key = str(item.get("ratingKey") or "")
        if not key or key in results or item.get("type") not in ("movie", "show"):
            return
        genres = [g["tag"] for g in _entries(item, "Genre") if g.get("tag")]
        if anime and "Anime" not in genres:
            genres.insert(0, "Anime")
        results[key] = {
            "id": key,
            "name": item.get("title") or "Unknown",
            "type": "Movie" if item["type"] == "movie" else "Series",
            "year": item.get("year"),
            "overview": (item.get("summary") or "")[:250],
            "runtime_minutes": _minutes(item.get("duration")),
            "image_tag": item.get("thumb"),  # Plex uses thumb path, not a tag hash
            "genres": genres,
        }

    # -------------------------------------------------------------------------
    # Seasons / Episodes
    # -------------------------------------------------------------------------
    async def _get_children(self, item_id: str, kind: str) -> list[dict]:
        if not _RATING_KEY.fullmatch(item_id):
            raise NotFoundError("This item does not belong to the Plex library")
        container = await self._container(f"/library/metadata/{item_id}/children", timeout=15)
        return [c for c in _entries(container) if c.get("type") == kind and c.get("ratingKey")]

    async def get_seasons(self, series_id: str) -> list[dict]:
        return [
            {
                "id": str(item["ratingKey"]),
                "name": item.get("title") or f"Season {item.get('index', '?')}",
                "season_number": item.get("index"),
                "image_tag": item.get("thumb"),
            }
            for item in await self._get_children(series_id, "season")
        ]

    async def get_episodes(self, series_id: str, season_id: str) -> list[dict]:
        return [
            {
                "id": str(item["ratingKey"]),
                "name": item.get("title") or f"Episode {item.get('index', '?')}",
                "season_number": item.get("parentIndex"),
                "episode_number": item.get("index"),
                "overview": (item.get("summary") or "")[:250],
                "runtime_minutes": _minutes(item.get("duration")),
                "image_tag": item.get("thumb"),
            }
            for item in await self._get_children(season_id, "episode")
        ]

    async def _lookup_items(self, item_ids: list[str]) -> dict[str, dict]:
        """
        Metadata of the items that exist. One request per item, because PMS answers 404 for
        a whole batch when any id in it is missing.
        """
        ids = [i for i in dict.fromkeys(item_ids) if _RATING_KEY.fullmatch(i)]
        gate = asyncio.Semaphore(6)

        async def lookup(client: httpx.AsyncClient, item_id: str) -> dict | None:
            async with gate:
                try:
                    found = _entries(await self._container(f"/library/metadata/{item_id}", client=client))
                except NotFoundError:
                    return None
            return found[0] if found else None

        async with httpx.AsyncClient(timeout=10) as client:
            items = await asyncio.gather(*(lookup(client, item_id) for item_id in ids))
        return {item_id: item for item_id, item in zip(ids, items) if item}

    async def get_items_runtime(self, item_ids: list[str]) -> dict[str, int | None]:
        items = await self._lookup_items([str(i) for i in item_ids])
        return {item_id: _seconds(item.get("duration")) or None for item_id, item in items.items()}

    # -------------------------------------------------------------------------
    # Sessions
    # -------------------------------------------------------------------------
    async def _get_playing(self) -> list[tuple[dict, dict]]:
        """What PMS is streaming, as (session, metadata) pairs. Raises ProviderError."""
        playing = []
        for item in _entries(await self._container("/status/sessions", timeout=8)):
            player = item.get("Player") or {}
            active = _player_state(item) in ("playing", "buffering")
            playing.append(({
                "id": player.get("machineIdentifier") or "",
                "device_name": player.get("title") or player.get("device") or "Unknown",
                "client": player.get("product") or "Plex",
                "player_ip": private_ipv4(player.get("address")) or "",
                "is_active": active,
                "supports_remote_control": True,
                "now_playing": item.get("title") if active else None,
                "user_name": (item.get("User") or {}).get("title"),
            }, item))
        return playing

    async def get_sessions(self) -> list[dict]:
        """
        Get all Plex player sessions, merging active playback sessions (/status/sessions)
        and registered companion clients (/clients).
        """
        sessions: dict[str, dict] = {}
        for session, _ in await self._get_playing():
            key = session["id"] or session["device_name"]
            if key not in sessions or session["is_active"]:
                sessions[key] = session

        try:
            clients = _entries(await self._container("/clients", timeout=8), "Server")
        except ProviderError as e:
            logger.debug(f"Plex: Could not list companion clients: {e}")
            clients = []
        for client in clients:
            name = client.get("name") or client.get("device") or "Unknown"
            address = private_ipv4(client.get("address")) or private_ipv4(client.get("host")) or ""
            known = sessions.setdefault(client.get("machineIdentifier") or name, {
                "id": client.get("machineIdentifier") or "",
                "device_name": name,
                "client": client.get("product") or "Plex",
                "player_ip": address,
                "is_active": False,
                "supports_remote_control": True,
                "now_playing": None,
            })
            known["player_ip"] = known["player_ip"] or address
        return list(sessions.values())

    def _match_tv(self, sessions: list[dict]) -> dict | None:
        """The configured TV among sessions: by player id, then address, then device name."""
        for session in sessions:
            if self.player_machine_id and session["id"].lower() == self.player_machine_id.lower():
                return session
        # An address can pass to someone's phone, so anything that is clearly not a TV is out
        sessions = [s for s in sessions if not is_browser_or_phone(s["client"])]
        for session in sessions:
            if self.player_ip and session["player_ip"] == self.player_ip:
                return session
        named = matches_by_name(self.tv_device_name, sessions)
        if len({s["id"] for s in named}) > 1:
            logger.warning(
                f"Plex: {len(named)} players match the name '{self.tv_device_name}'. Set the player's IP address "
                "or client identifier in Settings to choose one."
            )
            return None
        return named[0] if named else None

    async def _identify_player(self, address: str) -> dict | None:
        """
        Ask whatever listens on the companion port who it is. None if nothing answers,
        an empty dict if it answers without identifying itself.
        """
        if not is_valid_host(address):
            return None
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                resp = await client.get(f"http://{address}:{_COMPANION_PORT}/resources", headers=_PLEX_HEADERS)
        except httpx.RemoteProtocolError:
            return {}
        except (httpx.HTTPError, httpx.InvalidURL):
            return None
        return {key: html.unescape(value) for key, value in _PLAYER_IDENTITY.findall(resp.text)}

    def _session_from_identity(self, identity: dict) -> dict | None:
        """
        A session for the player found at player_ip. PMS often does not list an idle TV app
        at all, so this is the usual way to find a TV that has just been woken.
        """
        product = identity.get("product") or "Plex"
        if is_browser_or_phone(product) or identity.get("deviceClass") in ("phone", "tablet"):
            logger.warning(f"Plex: The player at {self.player_ip} is '{product}', not a TV")
            return None
        return {
            "id": identity.get("machineIdentifier") or self.player_machine_id or _UNIDENTIFIED_PLAYER,
            "device_name": identity.get("title") or self.tv_device_name or "Plex TV",
            "client": product,
            "player_ip": self.player_ip,
            "is_active": False,
            "supports_remote_control": True,
            "now_playing": None,
        }

    async def _find_listed_tv(self) -> dict | None:
        try:
            return self._match_tv(await self.get_sessions())
        except ProviderError as e:
            logger.warning(f"Plex: Could not list player sessions: {e}")
            return None

    async def find_tv_session(self) -> dict | None:
        """The configured TV's player, as listed by PMS or found listening at player_ip."""
        session = await self._find_listed_tv()
        if session:
            return session
        identity = await self._identify_player(self.player_ip)
        return None if identity is None else self._session_from_identity(identity)

    async def wait_for_tv_session(self, timeout: float = 45.0, interval: float = 2.5) -> dict | None:
        """
        Poll until the TV's player answers on its companion port. A player that PMS lists but
        that does not answer us directly is accepted after a while: PMS may still reach it.
        """
        async def locate() -> tuple[dict | None, bool]:
            session = await self._find_listed_tv()
            identity = await self._identify_player((session and session["player_ip"]) or self.player_ip)
            if session or identity is None:
                return session, identity is not None
            return self._session_from_identity(identity), True

        return await self._poll_for_tv(locate, timeout, interval)

    async def list_tv_candidates(self) -> list[dict]:
        """TV-like Plex players and their LAN addresses."""
        try:
            sessions = await self.get_sessions()
        except Exception as e:
            logger.debug(f"Plex: Could not list TV candidates: {e}")
            return []
        return [
            {"name": s["device_name"], "ip": s["player_ip"], "client": s["client"]}
            for s in sessions
            if s["player_ip"] and looks_like_tv(s["client"], s["device_name"])
        ]

    async def get_playback_state(self, session_id: str) -> PlaybackState:
        """What PMS is streaming to the TV. Other players are ignored."""
        try:
            playing = await self._get_playing()
            mine = [pair for pair in playing if session_id and pair[0]["id"] == session_id]
            if not mine:
                tv = self._match_tv([session for session, _ in playing])
                mine = [pair for pair in playing if pair[0] is tv]
            if not mine:
                return PlaybackState("idle", session_id=session_id)

            # While one item follows another, PMS can briefly list both
            session, item = max(mine, key=lambda pair: _STATE_RANK.get(_player_state(pair[1]), 0))
            state = _player_state(item)
            show, title = item.get("grandparentTitle"), item.get("title")
            return PlaybackState(
                state=state if state in _STATE_RANK else "idle",
                item_id=str(item["ratingKey"]) if item.get("ratingKey") else None,
                title=f"{show} - {title}" if show and title else title,
                position_seconds=_seconds(item.get("viewOffset") or 0),
                duration_seconds=_seconds(item.get("duration")),
                session_id=session["id"] or session_id,
            )
        except Exception as e:
            logger.warning(f"Plex: Could not read the playback state: {str(e) or type(e).__name__}")
            return PlaybackState("unknown", session_id=session_id)

    # -------------------------------------------------------------------------
    # Playback — Plex Companion Protocol
    # -------------------------------------------------------------------------
    async def play_on_session(
        self,
        session_id: str,
        item_ids: list[str],
        audio_language: str | None = None,
        subtitle_enabled: bool | None = None,
        subtitle_language: str | None = None,
    ) -> bool:
        """
        Queue the items on PMS and tell the TV to play the queue. Raises PlaybackError with
        the reason if any item is missing, the queue is wrong, or the player refuses.
        """
        ids = [str(i) for i in item_ids]
        if not ids:
            raise PlaybackError("There is nothing to play")
        try:
            items = await self._lookup_items(ids)
            missing = [i for i in ids if i not in items]
            if missing:
                raise PlaybackError(f"{len(missing)} of {len(ids)} items are no longer in the Plex library")
            for item in items.values():
                if item.get("type") in ("show", "season"):
                    raise PlaybackError(f"'{item.get('title')}' is a series. Pick an episode instead.")

            if audio_language or subtitle_enabled is not None:
                for item in items.values():
                    await self._set_tracks(item, audio_language, subtitle_enabled, subtitle_language)
            queue_id = await self._create_play_queue(ids)
            server_id = await self._get_server_machine_id()
        except PlaybackError:
            raise
        except ProviderError as e:
            raise PlaybackError(str(e)) from e

        server = httpx.URL(self.base_url)
        problem = await self._send_to_player(session_id, "playMedia", {
            "providerIdentifier": "com.plexapp.plugins.library",
            "machineIdentifier": server_id,
            "protocol": server.scheme,
            "address": server.host,
            "port": str(server.port or (443 if server.scheme == "https" else 80)),
            "offset": 0,
            "key": f"/library/metadata/{ids[0]}",
            "type": "video",
            "containerKey": f"/playQueues/{queue_id}?window=100&own=1",
            "token": await self._get_delegation_token(),
        })
        if problem:
            raise PlaybackError(f"The Plex app on the TV did not accept the play command: {problem}")
        return True

    async def stop_session(self, session_id: str) -> bool:
        """Stop the TV's player."""
        try:
            problem = await self._send_to_player(session_id, "stop", {"type": "video"})
        except Exception as e:
            problem = str(e) or type(e).__name__
        if problem:
            logger.warning(f"Plex: Could not stop playback: {problem}")
        return not problem

    async def _send_to_player(self, session_id: str, command: str, params: dict) -> str:
        """
        Send /player/playback/<command> to the TV: directly, then through PMS.
        Returns "" once accepted, or the reason why neither way worked.
        """
        target_id = "" if session_id == _UNIDENTIFIED_PLAYER else session_id
        path = f"/player/playback/{command}"
        headers = dict(_PLEX_HEADERS)
        if target_id:
            headers["X-Plex-Target-Client-Identifier"] = target_id

        address, problem = await self._locate_player(target_id)
        if address:
            logger.info(f"Plex Companion: Sending {command} to {address}:{_COMPANION_PORT}")
            try:
                async with httpx.AsyncClient(timeout=8) as client:
                    resp = await client.get(
                        f"http://{address}:{_COMPANION_PORT}{path}",
                        headers=headers,
                        params={**params, "commandID": next(_command_ids)},
                    )
                problem = self._companion_problem(resp)
            except (httpx.HTTPError, httpx.InvalidURL) as e:
                problem = f"no answer from {address} ({type(e).__name__})"
            if not problem:
                return ""
        logger.warning(f"Plex Companion: Direct {command} failed: {problem}")
        if not target_id:
            return problem

        logger.info(f"Plex Companion: Sending {command} via PMS for player {target_id}")
        try:
            resp = await self._request(
                "GET", path, {**params, "commandID": next(_command_ids)}, {**headers, "X-Plex-Token": self.token}
            )
            proxy_problem = self._companion_problem(resp)
        except ProviderError as e:
            proxy_problem = str(e)
        if not proxy_problem:
            return ""
        logger.warning(f"Plex Companion: {command} via PMS failed: {proxy_problem}")
        return f"{problem}; via the server: {proxy_problem}"

    async def _locate_player(self, target_id: str) -> tuple[str, str]:
        """(address to send commands to, "") or ("", reason there is none)."""
        try:
            for session in await self.get_sessions():
                if target_id and session["id"] == target_id and session["player_ip"]:
                    return session["player_ip"], ""
        except ProviderError as e:
            logger.debug(f"Plex: Could not look up the player's address: {e}")
        if not is_valid_host(self.player_ip):
            return "", "the player's address is not known"
        # Nothing ties the configured address to this player yet, and DHCP may have given
        # it to another device, which must not receive the command or our token.
        identity = await self._identify_player(self.player_ip) or {}
        found_id = identity.get("machineIdentifier")
        if (found_id and target_id and found_id != target_id) or not self._session_from_identity(identity):
            return "", f"{self.player_ip} now belongs to a different Plex player"
        return self.player_ip, ""

    @staticmethod
    def _companion_problem(resp: httpx.Response) -> str:
        """Why a companion response is not a success, or "". Players report errors in the body too."""
        if resp.status_code not in (200, 201, 204):
            return f"HTTP {resp.status_code}"
        error = _COMPANION_ERROR.search(resp.text)
        return f"player error {error.group(1)}" if error else ""

    # -------------------------------------------------------------------------
    # Play queue
    # -------------------------------------------------------------------------
    async def _create_play_queue(self, item_ids: list[str]) -> str:
        """Create a play queue with exactly these items in this order and return its id."""
        server_id = await self._get_server_machine_id()

        def item_uri(item_id: str) -> str:
            return f"server://{server_id}/com.plexapp.plugins.library/library/metadata/{item_id}"

        if len(item_ids) > 1:
            keys = quote_plus(f"/library/metadata/{','.join(item_ids)}")
            queue_id, queued = await self._open_queue(f"library:///directory/{keys}")
            if queued == item_ids:
                return queue_id
            logger.info("Plex: Multi-item play queue is not what was asked for, adding the items one by one")

        queue_id, queued = await self._open_queue(item_uri(item_ids[0]))
        if queued != item_ids[:1]:
            raise PlaybackError("Plex could not create a play queue for this item")
        for item_id in item_ids[1:]:
            resp = await self._request("PUT", f"/playQueues/{queue_id}", {"uri": item_uri(item_id), "next": 0})
            if resp.status_code != 200:
                raise PlaybackError(f"Plex could not add an item to the play queue (HTTP {resp.status_code})")
        if len(item_ids) > 1 and self._queued_ids(await self._get_queue(queue_id, len(item_ids))) != item_ids:
            raise PlaybackError(f"Plex could not queue all {len(item_ids)} items in the right order")
        return queue_id

    async def _open_queue(self, uri: str) -> tuple[str, list[str]]:
        """
        POST a new queue and return (its id, the item ids in it). Both are empty on failure,
        which PMS reports as a 200 response without any items.
        """
        # continuous=0: otherwise Plex plays on into unrelated episodes after the last item
        resp = await self._request(
            "POST", "/playQueues", {"type": "video", "uri": uri, "continuous": 0, "shuffle": 0, "repeat": 0}
        )
        try:
            queue = resp.json()["MediaContainer"] if resp.status_code in (200, 201) else {}
            queue_id, queued = str(queue.get("playQueueID") or ""), self._queued_ids(queue)
        except (ValueError, KeyError, TypeError, AttributeError):
            queue_id, queued = "", []
        if not queue_id or not queued:
            logger.warning(f"Plex: No play queue was created (HTTP {resp.status_code})")
            return "", []
        total = int(queue.get("playQueueTotalCount") or 0)
        if total > len(queued):  # Only a window of a long queue is returned
            queued = self._queued_ids(await self._get_queue(queue_id, total))
        return queue_id, queued

    async def _get_queue(self, queue_id: str, size: int) -> dict:
        return await self._container(f"/playQueues/{queue_id}", {"own": 1, "window": max(size, 50)})

    @staticmethod
    def _queued_ids(queue: dict) -> list[str]:
        return [str(item.get("ratingKey")) for item in _entries(queue)]

    # -------------------------------------------------------------------------
    # Track preferences
    # -------------------------------------------------------------------------
    async def _set_tracks(
        self,
        item: dict,
        audio_language: str | None,
        subtitle_enabled: bool | None,
        subtitle_language: str | None,
    ) -> None:
        """Select the preferred streams on PMS, which every player then uses. Failure is not fatal."""
        for part in (part for media in _entries(item, "Media") for part in _entries(media, "Part")):
            streams = [s for s in _entries(part, "Stream") if s.get("id")]
            params: dict = {}
            if audio_language:
                audio = next((
                    s for s in streams if s.get("streamType") == 2 and language_matches(
                        audio_language, s.get("languageCode"), s.get("languageTag"), s.get("language")
                    )
                ), None)
                if audio:
                    params["audioStreamID"] = audio["id"]
                else:
                    logger.info(f"Plex: '{item.get('title')}' has no {audio_language} audio track")
            if subtitle_enabled is False:
                params["subtitleStreamID"] = 0
            elif subtitle_enabled:
                subtitle = choose_subtitle([
                    SubtitleTrack(
                        id=s["id"],
                        languages=(s.get("languageCode"), s.get("languageTag"), s.get("language")),
                        is_default=bool(s.get("default")),
                        is_forced=bool(s.get("forced")),
                    )
                    for s in streams if s.get("streamType") == 3
                ], subtitle_language)
                if subtitle is None:
                    logger.info(f"Plex: '{item.get('title')}' has no matching subtitle track")
                else:
                    params["subtitleStreamID"] = subtitle
            if not params or not part.get("id"):
                continue
            try:
                resp = await self._request("PUT", f"/library/parts/{part['id']}", params)
                if resp.status_code not in (200, 204):
                    logger.warning(f"Plex: Setting streams returned HTTP {resp.status_code}")
            except ProviderError as e:
                logger.warning(f"Plex: Could not set track preferences (playing anyway): {e}")

    # -------------------------------------------------------------------------
    # Image URL
    # -------------------------------------------------------------------------
    def get_image_url(self, item_id: str, image_tag: str | None = None, max_width: int = 300) -> str:
        """
        Resized artwork from PMS. image_tag is a thumb path such as /library/metadata/123/thumb/456.
        It comes from the browser, so anything else is ignored rather than fetched with our token.
        Raises NotFoundError if item_id cannot be a Plex item.
        """
        if not _RATING_KEY.fullmatch(item_id):
            raise NotFoundError("This item does not belong to the Plex library")
        artwork = image_tag if _ARTWORK_PATH.fullmatch(image_tag or "") else f"/library/metadata/{item_id}/thumb"
        width = max(50, min(int(max_width), 1000))
        return (
            f"{self.base_url}/photo/:/transcode"
            f"?width={width}&height={width * 3 // 2}&minSize=1&upscale=0&url={quote(artwork, safe='')}"
        )

    def get_image_headers(self) -> dict[str, str]:
        return {**self.auth_headers, "Accept": "image/*"}
