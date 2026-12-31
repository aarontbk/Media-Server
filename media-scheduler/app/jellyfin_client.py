import logging
import re

from app.config import get_settings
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

logger = logging.getLogger(__name__)

_TICKS_PER_SECOND = 10_000_000
_PAGE_SIZE = 500
_ID_BATCH = 50  # Keeps the ids of a long playlist within the server's URL length limit

_ITEM_ID = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_IMAGE_TAG = re.compile(r"[0-9a-zA-Z]+")

_LIST_FIELDS = "Overview,RunTimeTicks,ProductionYear,PrimaryImageAspectRatio,Status,AirDays,Genres"
_EPISODE_FIELDS = "Overview,RunTimeTicks,IndexNumber,ParentIndexNumber"


def _seconds(ticks) -> int | None:
    return int(ticks) // _TICKS_PER_SECOND if isinstance(ticks, (int, float)) else None


def _minutes(ticks) -> int | None:
    seconds = _seconds(ticks)
    return seconds // 60 if seconds else None


def _normal_id(item_id: str) -> str:
    return item_id.replace("-", "").lower()


def _primary_image(item: dict) -> str | None:
    return (item.get("ImageTags") or {}).get("Primary")


def _check_id(item_id: str) -> str:
    if not _ITEM_ID.fullmatch(item_id):
        raise NotFoundError("This item does not belong to the Jellyfin library")
    return item_id


class JellyfinClient(HTTPMediaProvider):
    """Client for interacting with the Jellyfin REST API."""

    name = "Jellyfin"

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        user_id: str | None = None,
        tv_device_name: str | None = None,
        tv_ip: str = "",
    ):
        settings = get_settings()
        self.base_url = (base_url if base_url is not None else settings.jellyfin_url).strip().rstrip("/")
        self.api_key = (api_key if api_key is not None else settings.jellyfin_api_key).strip()
        self.user_id = (user_id if user_id is not None else settings.jellyfin_user_id).strip()
        self.tv_device_name = tv_device_name if tv_device_name is not None else settings.tv_device_name
        self.tv_ip = tv_ip  # Only used to tell several TVs apart
        self._tv_device_id: str | None = None

    @property
    def auth_headers(self) -> dict[str, str]:
        h = {
            "Accept": "application/json",
        }
        if self.api_key:
            h["Authorization"] = f'MediaBrowser Client="MediaScheduler", Device="Server", DeviceId="ms-scheduler-01", Version="1.2.0", Token="{self.api_key}"'
            h["X-Emby-Token"] = self.api_key
            h["X-MediaBrowser-Token"] = self.api_key
        return h

    async def _get_items(self, path: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        """GET a listing. Returns the response object with 'Items' guaranteed to be a list of dicts."""
        data = await self._get_json(path, params, timeout)
        if not isinstance(data, dict) or not isinstance(data.get("Items"), list):
            raise ProviderError("Jellyfin sent a response that could not be read")
        return {**data, "Items": [item for item in data["Items"] if isinstance(item, dict) and item.get("Id")]}

    async def _user_params(self) -> dict:
        user_id = await self.get_valid_user_id()
        return {"userId": user_id} if user_id else {}

    async def get_valid_user_id(self) -> str | None:
        """Resolve a valid user ID. If not explicitly set, fetch users from Jellyfin and pick the first."""
        if not self.user_id:
            users = await self.list_users()
            chosen = next((u for u in users if u["is_admin"]), users[0] if users else None)
            self.user_id = chosen["id"] if chosen else ""
        return self.user_id or None

    async def test_connection(self) -> dict:
        """Test connection to the Jellyfin server and validate API key."""
        if not self.base_url or not self.api_key:
            return {"connected": False, "error": "Jellyfin URL or API Key is missing"}
        try:
            data = await self._get_json("/System/Info", timeout=3)
            if not isinstance(data, dict):
                raise ProviderError("The server did not answer like a Jellyfin server")
            users = await self.list_users()
        except ProviderError as e:
            return {"connected": False, "error": str(e)}
        return {
            "connected": True,
            "server_name": data.get("ServerName") or "Jellyfin Server",
            "version": data.get("Version") or "Unknown",
            "id": data.get("Id") or "",
            "users": users,
        }

    async def list_users(self) -> list[dict]:
        """Fetch all users from the Jellyfin server."""
        data = await self._get_json("/Users", timeout=5)
        return [
            {
                "id": u["Id"],
                "name": u.get("Name") or "Unknown",
                "is_admin": bool((u.get("Policy") or {}).get("IsAdministrator")),
                "has_password": bool(u.get("HasPassword")),
            }
            for u in (data if isinstance(data, list) else [])
            if isinstance(u, dict) and u.get("Id")
        ]

    # -------------------------------------------------------------------------
    # Library
    # -------------------------------------------------------------------------
    async def _get_all(self, params: dict, limit: int) -> list[dict]:
        """Fetch every page of an /Items query, up to limit items."""
        items: list[dict] = []
        while len(items) < limit:
            size = min(_PAGE_SIZE, limit - len(items))
            data = await self._get_items("/Items", {
                "recursive": "true",
                "fields": _LIST_FIELDS,
                "sortBy": "SortName",
                "sortOrder": "Ascending",
                **params,
                "startIndex": len(items),
                "limit": size,
            }, timeout=20)
            items += data["Items"]
            total = data.get("TotalRecordCount") or 0
            if not data["Items"] or (len(items) >= total if total else len(data["Items"]) != size):
                break
        return items

    async def _get_anime_library_ids(self) -> list[str]:
        libraries = (await self._get_items("/Library/MediaFolders"))["Items"]
        return [lib["Id"] for lib in libraries if "anime" in (lib.get("Name") or "").lower()]

    async def search_media(
        self,
        query: str | None = None,
        media_type: str = "Movie,Series",
        category: str | None = None,
        genres: str | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        """
        Search or browse Jellyfin library for movies, series, or anime.
        Supports category='anime' by searching libraries named 'Anime' and filtering by genre.
        """
        params = {**await self._user_params(), "includeItemTypes": media_type}
        if query and query.strip():
            params["searchTerm"] = query.strip()
        if genres:
            params["genres"] = genres

        anime = (category or "").strip().lower() == "anime"
        if anime:
            searches = [{**params, "parentId": i} for i in await self._get_anime_library_ids()]
            searches.append({**params, "genres": "Anime"})
        else:
            searches = [params]

        results: dict[str, dict] = {}
        for search in searches:
            for item in await self._get_all(search, limit):
                item_genres = list(item.get("Genres") or [])
                if anime and "Anime" not in item_genres:
                    item_genres.insert(0, "Anime")
                results.setdefault(item["Id"], {
                    "id": item["Id"],
                    "name": item.get("Name") or "Unknown",
                    "type": item.get("Type") or "Series",
                    "year": item.get("ProductionYear"),
                    "overview": (item.get("Overview") or "")[:250],
                    "runtime_minutes": _minutes(item.get("RunTimeTicks")),
                    "image_tag": _primary_image(item),
                    "genres": item_genres,
                })
        return sorted(results.values(), key=lambda item: item["name"].casefold())[:limit]

    async def _get_children(self, path: str, params: dict, fallback: dict) -> list[dict]:
        """List seasons or episodes, falling back to a plain item query if that finds nothing."""
        user = await self._user_params()
        try:
            items = (await self._get_items(path, {**user, **params}))["Items"]
            if items:
                return items
        except ProviderError as e:
            logger.debug(f"Jellyfin: {path} failed, trying the item query: {e}")
        return (await self._get_items("/Items", {
            **user, **fallback, "sortBy": "IndexNumber", "sortOrder": "Ascending",
        }))["Items"]

    async def get_seasons(self, series_id: str) -> list[dict]:
        """Get seasons for a TV series, with fallback to items query."""
        items = await self._get_children(
            f"/Shows/{_check_id(series_id)}/Seasons", {}, {"parentId": series_id, "includeItemTypes": "Season"}
        )
        seasons = [
            {
                "id": item["Id"],
                "name": item.get("Name") or f"Season {item.get('IndexNumber', '?')}",
                "season_number": item.get("IndexNumber"),
                "image_tag": _primary_image(item),
            }
            for item in items
        ]
        return sorted(seasons, key=lambda s: s["season_number"] or 0)

    async def get_episodes(self, series_id: str, season_id: str) -> list[dict]:
        """Get episodes for a specific season, with fallback to items query."""
        _check_id(season_id)
        items = await self._get_children(
            f"/Shows/{_check_id(series_id)}/Episodes",
            {"seasonId": season_id, "fields": _EPISODE_FIELDS},
            {"parentId": season_id, "includeItemTypes": "Episode", "fields": _EPISODE_FIELDS},
        )
        episodes = [
            {
                "id": item["Id"],
                "name": item.get("Name") or f"Episode {item.get('IndexNumber', '?')}",
                "season_number": item.get("ParentIndexNumber"),
                "episode_number": item.get("IndexNumber"),
                "overview": (item.get("Overview") or "")[:250],
                "runtime_minutes": _minutes(item.get("RunTimeTicks")),
                "image_tag": _primary_image(item),
            }
            for item in items
        ]
        return sorted(episodes, key=lambda e: e["episode_number"] or 0)

    async def _lookup_items(self, item_ids: list[str], fields: str = "") -> dict[str, dict]:
        """Items that exist and have a file, keyed by the id as it was asked for."""
        ids = [i for i in dict.fromkeys(item_ids) if _ITEM_ID.fullmatch(i)]
        if not ids:
            return {}
        user = await self._user_params()
        found: dict[str, dict] = {}
        for start in range(0, len(ids), _ID_BATCH):
            params = {**user, "ids": ",".join(ids[start:start + _ID_BATCH])}
            if fields:
                params["fields"] = fields
            for item in (await self._get_items("/Items", params))["Items"]:
                if item.get("LocationType") != "Virtual":  # Listed as missing from the collection
                    found[_normal_id(item["Id"])] = item
        return {i: found[_normal_id(i)] for i in ids if _normal_id(i) in found}

    async def get_items_runtime(self, item_ids: list[str]) -> dict[str, int | None]:
        items = await self._lookup_items([str(i) for i in item_ids])
        return {item_id: _seconds(item.get("RunTimeTicks")) or None for item_id, item in items.items()}

    # -------------------------------------------------------------------------
    # Sessions
    # -------------------------------------------------------------------------
    async def _get_raw_sessions(self) -> list[dict]:
        data = await self._get_json("/Sessions", timeout=5)
        if not isinstance(data, list):
            raise ProviderError("Jellyfin sent a response that could not be read")
        return [s for s in data if isinstance(s, dict) and s.get("Id")]

    @staticmethod
    def _describe_session(s: dict) -> dict:
        item = s.get("NowPlayingItem")
        active = bool(item) and not (s.get("PlayState") or {}).get("IsPaused")
        return {
            "id": s["Id"],
            "device_name": s.get("DeviceName") or "Unknown",
            "client": s.get("Client") or "Unknown",
            "player_ip": private_ipv4(s.get("RemoteEndPoint")) or "",
            "is_active": active,
            "supports_remote_control": bool(s.get("SupportsRemoteControl")),
            "now_playing": item.get("Name") if active else None,
            "user_name": s.get("UserName"),
        }

    async def get_sessions(self) -> list[dict]:
        """Get all active Jellyfin sessions."""
        return [self._describe_session(s) for s in await self._get_raw_sessions()]

    def _match_tv(self, raw_sessions: list[dict]) -> tuple[dict | None, bool]:
        """
        The configured TV among raw sessions, and whether that is certain. The configured
        name is often a friendly one that the app does not know, so the only connected
        TV app is taken as a match too, but not as a certain one if its address differs.
        """
        latest_first = sorted(raw_sessions, key=lambda s: s.get("LastActivityDate") or "", reverse=True)
        raw = {s["Id"]: s for s in latest_first}
        players = [d for d in map(self._describe_session, latest_first) if not is_browser_or_phone(d["client"])]
        named = matches_by_name(self.tv_device_name, players)
        pool = named or [p for p in players if looks_like_tv(p["client"], p["device_name"])]
        if not pool:
            return None, False
        at_address = [p for p in pool if self.tv_ip and p["player_ip"] == self.tv_ip]
        pool = at_address or pool
        devices = {raw[p["id"]].get("DeviceId") or p["id"] for p in pool}
        if len(devices) > 1:
            logger.warning(
                f"Jellyfin: {len(devices)} TVs could be '{self.tv_device_name}', using the most recently active: "
                f"{pool[0]['device_name']} ({pool[0]['client']})"
            )
        certain = bool(named or at_address) or (len(devices) == 1 and not self.tv_ip)
        return raw[pool[0]["id"]], certain

    async def _locate_controllable_tv(self) -> tuple[dict | None, bool]:
        try:
            sessions = await self._get_raw_sessions()
        except ProviderError as e:
            logger.warning(f"Jellyfin: Could not list player sessions: {e}")
            return None, False
        # A closed app stays listed for a while, without remote control
        session, certain = self._match_tv([s for s in sessions if s.get("SupportsRemoteControl")])
        if not session:
            return None, False
        self._tv_device_id = session.get("DeviceId")
        return self._describe_session(session), certain

    async def find_tv_session(self) -> dict | None:
        """Find the target TV session by device name or TV client."""
        return (await self._locate_controllable_tv())[0]

    async def wait_for_tv_session(self, timeout: float = 45.0, interval: float = 2.5) -> dict | None:
        return await self._poll_for_tv(self._locate_controllable_tv, timeout, interval)

    def _current_session(self, session_id: str, sessions: list[dict]) -> dict | None:
        """
        The TV's session now. Restarting the app creates a new session id for the same
        device, while the old session can stay listed with nothing playing.
        """
        same = next((s for s in sessions if s["Id"] == session_id), None)
        if same:
            self._tv_device_id = same.get("DeviceId") or self._tv_device_id
        if self._tv_device_id:
            on_device = [s for s in sessions if s.get("DeviceId") == self._tv_device_id]
            if on_device:
                return max(on_device, key=lambda s: (
                    bool(s.get("NowPlayingItem")), s is same, s.get("LastActivityDate") or ""
                ))
        if same:
            return same
        session, certain = self._match_tv(sessions)
        return session if certain else None

    async def get_playback_state(self, session_id: str) -> PlaybackState:
        try:
            session = self._current_session(session_id, await self._get_raw_sessions())
            item = session.get("NowPlayingItem") if session else None
            if not item:
                return PlaybackState("idle", session_id=session["Id"] if session else session_id)
            play_state = session.get("PlayState") or {}
            show, title = item.get("SeriesName"), item.get("Name")
            return PlaybackState(
                state="paused" if play_state.get("IsPaused") else "playing",
                item_id=item.get("Id"),
                title=f"{show} - {title}" if show and title else title,
                position_seconds=_seconds(play_state.get("PositionTicks") or 0),
                duration_seconds=_seconds(item.get("RunTimeTicks")),
                session_id=session["Id"],
            )
        except Exception as e:
            logger.warning(f"Jellyfin: Could not read the playback state: {str(e) or type(e).__name__}")
            return PlaybackState("unknown", session_id=session_id)

    async def list_tv_candidates(self) -> list[dict]:
        """TV-like devices Jellyfin has seen, most recently active first, with their LAN addresses."""
        try:
            sessions = await self._get_raw_sessions()
        except Exception as e:
            logger.debug(f"Jellyfin: Could not list TV candidates: {e}")
            return []
        sessions.sort(key=lambda s: s.get("LastActivityDate") or "", reverse=True)
        candidates: dict[str, dict] = {}
        for s in map(self._describe_session, sessions):
            if s["player_ip"] and looks_like_tv(s["client"], s["device_name"]):
                candidates.setdefault(
                    s["player_ip"], {"name": s["device_name"], "ip": s["player_ip"], "client": s["client"]}
                )
        return list(candidates.values())

    # -------------------------------------------------------------------------
    # Playback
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
        Send PlayNow command to a session with optional audio and subtitle preferences.
        Jellyfin's command carries one pair of stream numbers, so they fit the first item.
        """
        ids = [str(i) for i in item_ids]
        if not ids:
            raise PlaybackError("There is nothing to play")
        try:
            items = await self._lookup_items(ids, "MediaStreams")
            missing = [i for i in ids if i not in items]
            if missing:
                raise PlaybackError(f"{len(missing)} of {len(ids)} items are no longer in the Jellyfin library")
            for item in items.values():
                if item.get("Type") in ("Series", "Season"):
                    raise PlaybackError(f"'{item.get('Name')}' is a series. Pick an episode instead.")

            session = self._current_session(session_id, await self._get_raw_sessions())
            if not session or not session.get("SupportsRemoteControl"):
                raise PlaybackError("The Jellyfin app on the TV is not connected for remote control")

            params = {
                "playCommand": "PlayNow",
                "itemIds": ",".join(ids),
                **self._choose_streams(items[ids[0]], audio_language, subtitle_enabled, subtitle_language),
            }
            resp = await self._request("POST", f"/Sessions/{session['Id']}/Playing", params, timeout=15)
        except PlaybackError:
            raise
        except ProviderError as e:
            raise PlaybackError(str(e)) from e
        if resp.status_code not in (200, 204):
            logger.error(f"Jellyfin: Play command returned HTTP {resp.status_code}: {resp.text[:200]}")
            raise PlaybackError(f"Jellyfin could not start playback on the TV (HTTP {resp.status_code})")
        logger.info(f"Playback started on session {session['Id']}")
        return True

    @staticmethod
    def _choose_streams(
        item: dict,
        audio_language: str | None,
        subtitle_enabled: bool | None,
        subtitle_language: str | None,
    ) -> dict:
        """Stream numbers of the preferred tracks, as parameters of the play command."""
        streams = [s for s in item.get("MediaStreams") or [] if isinstance(s.get("Index"), int)]
        params = {}
        if audio_language:
            audio = next((
                s for s in streams if s.get("Type") == "Audio" and language_matches(audio_language, s.get("Language"))
            ), None)
            if audio:
                params["audioStreamIndex"] = audio["Index"]
            else:
                logger.info(f"Jellyfin: '{item.get('Name')}' has no {audio_language} audio track")
        if subtitle_enabled is False:
            params["subtitleStreamIndex"] = -1
        elif subtitle_enabled:
            subtitle = choose_subtitle([
                SubtitleTrack(
                    id=s["Index"],
                    languages=(s.get("Language"),),
                    is_default=bool(s.get("IsDefault")),
                    is_forced=bool(s.get("IsForced")),
                )
                for s in streams if s.get("Type") == "Subtitle"
            ], subtitle_language)
            if subtitle is None:
                logger.info(f"Jellyfin: '{item.get('Name')}' has no matching subtitle track")
            else:
                params["subtitleStreamIndex"] = subtitle
        return params

    async def stop_session(self, session_id: str) -> bool:
        """Stop the TV's player."""
        try:
            session = self._current_session(session_id, await self._get_raw_sessions())
            if not session:
                logger.warning("Jellyfin: Could not stop playback: the TV is not connected")
                return False
            resp = await self._request("POST", f"/Sessions/{session['Id']}/Playing/Stop")
        except Exception as e:
            logger.warning(f"Jellyfin: Could not stop playback: {str(e) or type(e).__name__}")
            return False
        if resp.status_code not in (200, 204):
            logger.warning(f"Jellyfin: Stop command returned HTTP {resp.status_code}")
        return resp.status_code in (200, 204)

    # -------------------------------------------------------------------------
    # Images
    # -------------------------------------------------------------------------
    def get_image_url(self, item_id: str, image_tag: str | None = None, max_width: int = 300) -> str:
        """Build URL for an item's primary image. Raises NotFoundError if item_id cannot be a Jellyfin item."""
        width = max(50, min(int(max_width), 1000))
        url = f"{self.base_url}/Items/{_check_id(item_id)}/Images/Primary?maxWidth={width}"
        if _IMAGE_TAG.fullmatch(image_tag or ""):
            url += f"&tag={image_tag}"
        return url

    def get_image_headers(self) -> dict[str, str]:
        return {**self.auth_headers, "Accept": "image/*"}
