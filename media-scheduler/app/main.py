import sys
import os
import json
import logging
import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timezone
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app import database
from app import scheduler as sched
from app.config import get_active_settings, get_timezone, save_active_settings
from app.database import AsyncSessionLocal, get_db, init_db
from app.media_provider import NotFoundError, PlaybackState, ProviderError
from app.models import JobRun, ScheduledJob, Playlist, PlaylistItem
from app.schemas import (
    ScheduleCreate, ScheduleUpdate, ScheduleResponse, ScheduleEnabledRequest,
    ScheduleSkipRequest, ScheduleStopRequest, JobRunResponse, MediaSearchResult,
    TVStatus, PlayNowRequest, PlayNowResponse, PlaylistPlayRequest,
    SeasonResult, EpisodeResult, SettingsUpdate, SettingsResponse,
    ADBConnectRequest, ADBStatusResponse, JellyfinUser, JellyfinTestResponse,
    PlaylistCreate, PlaylistUpdate, PlaylistResponse, PlaylistItemCreate,
    PlaylistItemResponse, PlaylistReorderRequest,
    PlexTestResponse, PlexLibrary, HealthResponse,
    SamsungTVStatus, SamsungWakeRequest, SamsungLaunchRequest, SamsungKeyRequest,
)
from app.provider_factory import get_media_provider, get_tv_controller

APP_VERSION = "1.3.0"

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown lifecycle."""
    logger.info(f"Starting Media Scheduler {APP_VERSION}...")
    await init_db()
    await sched.start_scheduler()
    yield
    logger.info("Shutting down Media Scheduler...")
    await sched.stop_scheduler()
    await database.engine.dispose()


def get_frontend_dir() -> str:
    """Resolve frontend static directory for both development and PyInstaller bundle."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass_frontend = os.path.join(sys._MEIPASS, "frontend")
        if os.path.exists(meipass_frontend):
            return meipass_frontend
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    local_frontend = os.path.join(base_dir, "frontend")
    if os.path.exists(local_frontend):
        return local_frontend
    return "frontend"

FRONTEND_DIR = get_frontend_dir()

app = FastAPI(title="Media Scheduler", version=APP_VERSION, lifespan=lifespan)

# --- Static Files ---
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/")
async def index():
    # Always revalidated, so a browser picks up the new versioned assets after an update
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico")
async def favicon():
    return FileResponse(os.path.join(FRONTEND_DIR, "logo.png"), media_type="image/png")


# --- Errors: every body is {"detail": "<readable string>"} ---
@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError):
    errors = []
    for error in exc.errors():
        field = next((part for part in reversed(error["loc"][1:]) if isinstance(part, str)), None)
        errors.append({"field": field, "message": error["msg"].removeprefix("Value error, ")})
    detail = "; ".join(
        f"{e['field'].replace('_', ' ').capitalize()}: {e['message']}" if e["field"] else e["message"] for e in errors
    )
    return JSONResponse({"detail": detail, "errors": errors}, status_code=422)


@app.exception_handler(ProviderError)
async def provider_error_handler(_request: Request, exc: ProviderError):
    status_code = 404 if isinstance(exc, NotFoundError) else 502
    return JSONResponse({"detail": str(exc) or "The media server request failed"}, status_code=status_code)


@app.exception_handler(sched.SchedulerUnavailableError)
async def scheduler_unavailable_handler(_request: Request, exc: sched.SchedulerUnavailableError):
    return JSONResponse({"detail": f"{exc}. Nothing was changed."}, status_code=503)


@app.exception_handler(Exception)
async def unexpected_error_handler(_request: Request, exc: Exception):
    return JSONResponse({"detail": f"Unexpected server error ({type(exc).__name__})"}, status_code=500)


def invalid(field: str, message: str) -> RequestValidationError:
    """A validation error for rules that need more than the request itself to check."""
    return RequestValidationError([{"type": "value_error", "loc": ("body", field), "msg": message}])


# --- Helpers ---
class SharedResult:
    """Remembers one async result briefly and lets concurrent callers share its computation."""

    def __init__(self, ttl: float):
        self.ttl = ttl
        self.clear()

    def clear(self) -> None:
        self._key = None
        self._task: asyncio.Task | None = None
        self._finished_at: float | None = None

    async def get(self, key, compute: Callable[[], Awaitable]):
        expired = self._finished_at is not None and time.monotonic() - self._finished_at >= self.ttl
        if self._task is None or key != self._key or expired:
            self._key, self._finished_at = key, None
            self._task = asyncio.create_task(compute())
            self._task.add_done_callback(self._on_done)
        return await asyncio.shield(self._task)

    def _on_done(self, task: asyncio.Task) -> None:
        if task is self._task:
            failed = task.cancelled() or task.exception() is not None
            self._finished_at = float("-inf") if failed else time.monotonic()


async def load_config() -> dict:
    """The active settings, without keeping a database session open during network calls."""
    async with AsyncSessionLocal() as session:
        return await get_active_settings(session)


async def within(deadline: float, awaitable: Awaitable, default):
    """The awaitable's result, or the default if it fails or is not ready by the deadline."""
    try:
        return await asyncio.wait_for(awaitable, max(0.01, deadline - time.monotonic()))
    except Exception as e:
        logger.debug(f"Status check failed: {type(e).__name__}: {e}")
        return default


# --- Health ---
@app.get("/api/health", response_model=HealthResponse)
async def health(response: Response):
    """Whether scheduled playback can be relied on. Does not contact the TV or media servers."""
    problems = []
    if database.migration_error:
        problems.append(f"The database could not be updated: {database.migration_error}")
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(select(ScheduledJob.id).limit(1))
            cfg = await get_active_settings(session)
    except Exception as e:
        logger.error(f"Database check failed: {e}")
        problems.append(f"The database cannot be read ({type(e).__name__})")
        cfg = await get_active_settings()  # As mirrored to config.json
    database_ok = not problems

    timers = 0
    running = sched.is_scheduler_running()
    if running:
        try:
            timers = await sched.count_timers()
        except Exception as e:
            logger.error(f"Timer check failed: {e}")
            running = False
    if not running:
        problems.append("The scheduler is not running, so timers will not fire")

    if problems:
        response.status_code = 503
    active = sched.active_run()
    return HealthResponse(
        status="degraded" if problems else "ok",
        detail="; ".join(problems) or None,
        version=APP_VERSION,
        scheduler_running=running,
        database_ok=database_ok,
        timezone=get_timezone(cfg).key,
        server_timestamp=int(time.time()),
        active_job_id=active.job_id if active else None,
        scheduled_jobs=timers,
    )


# --- Settings & Device Setup Endpoints ---
def _settings_response(cfg: dict, **checks) -> SettingsResponse:
    return SettingsResponse(**{key: cfg[key] for key in SettingsResponse.model_fields if key in cfg}, **checks)


@app.get("/api/settings", response_model=SettingsResponse)
async def get_settings_endpoint(check: bool = Query(True, description="Test the connections too")):
    """Fetch current app configuration and, unless check=false, connectivity states."""
    cfg = await load_config()
    if not check:
        return _settings_response(cfg, adb_state="unknown", adb_message="Not checked")

    deadline = time.monotonic() + 5

    async def _test_jellyfin() -> dict:
        if cfg["media_provider"] != "jellyfin" or not cfg["jellyfin_url"] or not cfg["jellyfin_api_key"]:
            return {}
        return await within(deadline, get_media_provider(cfg).test_connection(), {})

    async def _test_adb() -> dict:
        if cfg["tv_type"] != "android" or not cfg["tv_ip"]:
            return {"state": "not_configured", "message": "No TV address is configured"}
        timed_out = {"state": "offline", "message": f"The TV at {cfg['tv_ip']} did not answer in time"}
        return await within(deadline, get_tv_controller(cfg).get_detailed_status(), timed_out)

    jellyfin, adb = await asyncio.gather(_test_jellyfin(), _test_adb())
    ready = adb.get("is_ready", False)
    return _settings_response(
        cfg,
        jellyfin_connected=jellyfin.get("connected", False),
        jellyfin_users=jellyfin.get("users", []) if jellyfin.get("connected") else [],
        adb_state=adb.get("state", "offline"),
        adb_is_ready=ready,
        adb_message=adb.get("message") or ("" if ready else "The TV cannot be reached"),
    )


@app.post("/api/settings", response_model=SettingsResponse)
async def update_settings_endpoint(data: SettingsUpdate, db: AsyncSession = Depends(get_db)):
    """Save settings. An empty string clears a value; fields left out keep theirs."""
    before = await get_active_settings(db)
    try:
        cfg = await save_active_settings(db, data.model_dump(exclude_unset=True))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"The settings could not be saved ({type(e).__name__})")
    if cfg["app_timezone"] != before["app_timezone"]:
        try:
            await sched.rearm_all_jobs()
        except Exception:
            logger.exception("Could not move the timers to the new time zone")
            raise HTTPException(
                status_code=500,
                detail="The time zone was saved, but the timers could not be updated. Restart Media Scheduler.",
            )
    return _settings_response(cfg, adb_state="unknown", adb_message="Not checked")


@app.get("/api/jellyfin/test", response_model=JellyfinTestResponse)
async def test_jellyfin(url: str | None = Query(None), api_key: str | None = Query(None)):
    """Test Jellyfin connection with current or supplied credentials."""
    cfg = await load_config()
    cfg.update(
        media_provider="jellyfin",
        jellyfin_url=url or cfg["jellyfin_url"],
        jellyfin_api_key=api_key if api_key is not None else cfg["jellyfin_api_key"],
    )
    res = await get_media_provider(cfg).test_connection()
    return JellyfinTestResponse(
        connected=res.get("connected", False),
        server_name=res.get("server_name"),
        version=res.get("version"),
        id=res.get("id"),
        users=[JellyfinUser(**u) for u in res.get("users") or []],
        error=res.get("error"),
    )


@app.get("/api/plex/test", response_model=PlexTestResponse)
async def test_plex(url: str | None = Query(None), token: str | None = Query(None)):
    """Test Plex connection with current or supplied credentials."""
    cfg = await load_config()
    cfg.update(
        media_provider="plex",
        plex_url=url or cfg["plex_url"],
        plex_token=token if token is not None else cfg["plex_token"],
    )
    if not cfg["plex_url"] or not cfg["plex_token"]:
        return PlexTestResponse(connected=False, error="Plex URL and token are required")

    res = await get_media_provider(cfg).test_connection()
    return PlexTestResponse(
        connected=res.get("connected", False),
        server_name=res.get("server_name"),
        version=res.get("version"),
        libraries=[PlexLibrary(**lib) for lib in res.get("libraries") or []],
        error=res.get("error"),
    )


# --- Samsung TV Operations ---
async def _get_samsung(**overrides):
    cfg = await load_config()
    cfg.update(tv_type="samsung", **{key: value for key, value in overrides.items() if value})
    return get_tv_controller(cfg), cfg


async def _save_samsung_token(tv, cfg: dict) -> None:
    """Persist a token acquired during pairing, or the TV would ask for permission again."""
    if tv.token and tv.token != cfg["samsung_ws_token"]:
        async with AsyncSessionLocal() as session:
            await save_active_settings(session, {"samsung_ws_token": tv.token})


@app.get("/api/tv/samsung/status", response_model=SamsungTVStatus)
async def samsung_tv_status():
    """Get Samsung TV power state via REST API."""
    tv, _ = await _get_samsung()
    return SamsungTVStatus(**await tv.get_detailed_status())


@app.post("/api/tv/samsung/wake")
async def samsung_tv_wake(data: SamsungWakeRequest):
    """Turn the Samsung TV on."""
    tv, cfg = await _get_samsung(samsung_tv_ip=data.ip, samsung_tv_mac=data.mac)
    if not cfg["samsung_tv_ip"]:
        raise HTTPException(status_code=400, detail="Samsung TV IP not configured")
    success = await tv.wake()
    await _save_samsung_token(tv, cfg)
    _tv_status.clear()
    if not success:
        raise HTTPException(status_code=502, detail=tv.last_error or "The Samsung TV did not turn on")
    return {"message": f"The Samsung TV at {cfg['samsung_tv_ip']} is on"}


@app.post("/api/tv/samsung/launch-app")
async def samsung_tv_launch_app(data: SamsungLaunchRequest):
    """Launch an app on Samsung Tizen TV by app ID."""
    tv, cfg = await _get_samsung(samsung_app_id=data.app_id)
    if not cfg["samsung_tv_ip"]:
        raise HTTPException(status_code=400, detail="Samsung TV IP not configured")
    if not await tv.launch_app():
        raise HTTPException(status_code=502, detail=tv.last_error or "App launch command failed")
    return {"message": f"App launch command sent to Samsung TV at {cfg['samsung_tv_ip']}"}


@app.post("/api/tv/samsung/key")
async def samsung_tv_key(data: SamsungKeyRequest):
    """Send a remote key event to Samsung TV via WebSocket."""
    tv, cfg = await _get_samsung()
    if not cfg["samsung_tv_ip"]:
        raise HTTPException(status_code=400, detail="Samsung TV IP not configured")
    success = await tv.send_key(data.key)
    await _save_samsung_token(tv, cfg)
    if not success:
        raise HTTPException(status_code=502, detail=tv.last_error or f"Key {data.key} failed")
    return {"message": f"Key {data.key} sent to Samsung TV"}


# --- TV & ADB Operations ---
TV_STATUS_BUDGET = 4.7  # Seconds; a TV that is off takes about 4 to report as such
_tv_status = SharedResult(ttl=5)
_tv_suggestion = SharedResult(ttl=60)


@app.get("/api/tv/status", response_model=TVStatus)
async def tv_status():
    """Get live TV status from the active media provider and TV controller."""
    cfg = await load_config()
    return await _tv_status.get(cfg, lambda: _read_tv_status(cfg))


async def _read_tv_status(cfg: dict) -> TVStatus:
    deadline = time.monotonic() + TV_STATUS_BUDGET
    media = get_media_provider(cfg)
    tv = get_tv_controller(cfg)
    is_android = cfg["tv_type"] != "samsung"
    tv_ip = cfg["tv_ip"] if is_android else cfg["samsung_tv_ip"]
    unknown = PlaybackState("unknown")

    async def _get_player() -> tuple[dict | None, PlaybackState]:
        try:
            session = await asyncio.wait_for(media.find_tv_session(), TV_STATUS_BUDGET)
        except Exception as e:
            logger.warning(f"Could not check media player sessions: {type(e).__name__}: {e}")
            return None, unknown
        if session is None:
            return None, PlaybackState("idle")
        return session, await within(deadline, media.get_playback_state(session["id"]), unknown)

    async def _get_tv() -> tuple[dict, bool | None]:
        timed_out = {"state": "offline", "message": f"The TV at {tv_ip} did not answer in time"}
        status = await within(deadline, tv.get_detailed_status(), timed_out)
        ready = status.get("is_ready", False)
        return status, await within(deadline, tv.is_screen_on(), None) if ready else None

    (session, playback), (control, screen_on) = await asyncio.gather(_get_player(), _get_tv())
    ready = control.get("is_ready", False)
    suggestion = None
    if is_android and tv_ip and not ready and control.get("state") != "unauthorized":
        # The search continues in the background if it misses this deadline
        found = _tv_suggestion.get((tv_ip, cfg["adb_port"]), lambda: _find_moved_tv(cfg))
        suggestion = await within(deadline, found, None)

    return TVStatus(
        session_found=session is not None,
        session_id=session["id"] if session else None,
        device_name=session["device_name"] if session else None,
        is_active=playback.is_active,
        adb_state=control.get("state", "offline"),
        adb_reachable=ready,
        adb_message=control.get("message") or ("" if ready else "The TV cannot be reached"),
        configured_tv_ip=tv_ip,
        configured_tv_name=cfg["tv_device_name"],
        tv_type=cfg["tv_type"],
        media_provider=cfg["media_provider"],
        screen_on=screen_on,
        playback_state=playback.state,
        now_playing=playback.title,
        checked_timestamp=int(time.time()),
        suggested_tv_ip=suggestion["ip"] if suggestion else None,
        suggested_tv_name=suggestion["name"] if suggestion else None,
    )


async def _find_moved_tv(cfg: dict) -> dict | None:
    """
    Look for the TV at a new address: routers hand out another one now and then, after which
    every wake-up fails. Candidates are TVs the media servers have seen that accept ADB.
    """
    names = [
        name for name, credentials in (("plex", ("plex_url", "plex_token")), ("jellyfin", ("jellyfin_url", "jellyfin_api_key")))
        if all(cfg[key] for key in credentials)
    ]
    names.sort(key=lambda name: name != cfg["media_provider"])
    found = await asyncio.gather(
        *(get_media_provider({**cfg, "media_provider": name}).list_tv_candidates() for name in names),
        return_exceptions=True,
    )
    candidates: dict[str, dict] = {}
    for devices in found:
        if isinstance(devices, BaseException):
            logger.warning(f"Could not list TVs: {devices}")
            continue
        for device in devices:
            if device.get("ip") and device["ip"] != cfg["tv_ip"]:
                candidates.setdefault(device["ip"], device)
    is_open = await asyncio.gather(*(_accepts_connections(ip, cfg["adb_port"]) for ip in candidates))
    return next((device for device, reachable in zip(candidates.values(), is_open) if reachable), None)


async def _accepts_connections(ip: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 1.5)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


@app.post("/api/tv/adb-connect", response_model=ADBStatusResponse)
async def adb_connect(data: ADBConnectRequest):
    """Trigger an explicit ADB connection attempt to TV, saving the address if one is given."""
    cfg = await load_config()
    supplied = {}
    if data.ip:
        supplied["tv_ip"] = data.ip
    if data.port:
        supplied["adb_port"] = data.port
    cfg.update(supplied, tv_type="android")
    if not cfg["tv_ip"]:
        raise HTTPException(status_code=400, detail="TV IP address is required")
    if supplied:
        async with AsyncSessionLocal() as session:
            await save_active_settings(session, supplied)

    res = await get_tv_controller(cfg).connect(cfg["tv_ip"], cfg["adb_port"])
    _tv_status.clear()
    return ADBStatusResponse(**res)


@app.post("/api/tv/test-wake")
async def test_wake_tv():
    """Test screen wake-up on TV (uses active TV controller). Does not open an app."""
    tv = get_tv_controller(await load_config())
    success = await tv.wake()
    _tv_status.clear()
    if not success:
        raise HTTPException(status_code=502, detail=tv.last_error or "The TV did not wake up")
    return {"message": "The TV screen is on"}


@app.post("/api/tv/test-sleep")
async def test_sleep_tv():
    """Test graceful sleep / turn-off command on TV."""
    tv = get_tv_controller(await load_config())
    success = await tv.turn_off_tv()
    _tv_status.clear()
    if not success:
        raise HTTPException(status_code=502, detail=tv.last_error or "The TV did not go to sleep")
    return {"message": "The TV is in standby"}


@app.post("/api/tv/test-launch")
async def test_launch_tv():
    """Test launching the media app on TV."""
    cfg = await load_config()
    tv = get_tv_controller(cfg)
    provider = cfg["media_provider"].capitalize()
    if not await tv.launch_app():
        raise HTTPException(status_code=502, detail=tv.last_error or f"Failed to launch {provider} on TV")
    return {"message": f"{provider} was opened on the TV"}


# --- Media Search & Library Browsing ---
_search_results = SharedResult(ttl=30)  # Spares the media server a full query for every page


@app.get("/api/search", response_model=list[MediaSearchResult])
@app.get("/api/media", response_model=list[MediaSearchResult])
async def search_media(
    response: Response,
    q: str | None = Query(None, description="Optional search term"),
    type: str = Query("Movie,Series", description="Comma-separated item types"),
    category: str | None = Query(None, description="Category filter (e.g. 'anime')"),
    genres: str | None = Query(None, description="Genre filter"),
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Search or browse the active media library. X-Total-Count holds the number of matches."""
    cfg = await load_config()
    results = await _search_results.get(
        (cfg, q, type, category, genres),
        lambda: get_media_provider(cfg).search_media(q, media_type=type, category=category, genres=genres),
    )
    response.headers["X-Total-Count"] = str(len(results))
    return results[offset:offset + limit]


@app.get("/api/series/{series_id}/seasons", response_model=list[SeasonResult])
async def get_seasons(series_id: str):
    """Get seasons for a TV series."""
    return await get_media_provider(await load_config()).get_seasons(series_id)


@app.get("/api/series/{series_id}/episodes", response_model=list[EpisodeResult])
async def get_episodes(series_id: str, season_id: str = Query(...)):
    """Get episodes for a season."""
    return await get_media_provider(await load_config()).get_episodes(series_id, season_id)


# --- Playlists API ---
def _format_playlist(pl: Playlist) -> PlaylistResponse:
    items = [PlaylistItemResponse.model_validate(item) for item in pl.items]
    return PlaylistResponse(
        id=pl.id,
        name=pl.name,
        description=pl.description,
        created_at=pl.created_at,
        items_count=len(items),
        total_runtime_minutes=sum(item.runtime_minutes or 0 for item in items),
        items=items,
    )


async def _get_playlist(db: AsyncSession, playlist_id: str) -> Playlist:
    result = await db.execute(
        select(Playlist)
        .where(Playlist.id == playlist_id)
        .options(selectinload(Playlist.items))
    )
    pl = result.scalar_one_or_none()
    if not pl:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return pl


@app.get("/api/playlists", response_model=list[PlaylistResponse])
async def list_playlists(db: AsyncSession = Depends(get_db)):
    """List all custom playlists with items."""
    result = await db.execute(
        select(Playlist)
        .options(selectinload(Playlist.items))
        .order_by(Playlist.created_at.desc())
    )
    playlists = result.scalars().all()
    return [_format_playlist(pl) for pl in playlists]


@app.post("/api/playlists", response_model=PlaylistResponse, status_code=201)
async def create_playlist(data: PlaylistCreate, db: AsyncSession = Depends(get_db)):
    """Create a new empty playlist."""
    pl = Playlist(name=data.name, description=data.description)
    db.add(pl)
    await db.commit()
    await db.refresh(pl, ["items"])
    return _format_playlist(pl)


@app.get("/api/playlists/{playlist_id}", response_model=PlaylistResponse)
async def get_playlist(
    playlist_id: str,
    check: bool = Query(False, description="Report which items are still in the library"),
):
    """Get playlist details and items."""
    async with AsyncSessionLocal() as session:
        response = _format_playlist(await _get_playlist(session, playlist_id))
        cfg = await get_active_settings(session)
    if check and response.items:
        try:
            found = await get_media_provider(cfg).get_items_runtime([item.jellyfin_item_id for item in response.items])
        except Exception as e:
            logger.warning(f"Could not check playlist {playlist_id} against the library: {e}")
        else:
            for item in response.items:
                item.available = item.jellyfin_item_id in found
    return response


@app.put("/api/playlists/{playlist_id}", response_model=PlaylistResponse)
async def update_playlist(playlist_id: str, data: PlaylistUpdate, db: AsyncSession = Depends(get_db)):
    """Update playlist title or description."""
    pl = await _get_playlist(db, playlist_id)
    if data.name is not None:
        pl.name = data.name
    if data.description is not None:
        pl.description = data.description
    await db.commit()
    return _format_playlist(pl)


@app.delete("/api/playlists/{playlist_id}", status_code=204)
async def delete_playlist(
    playlist_id: str,
    force: bool = Query(False, description="Also delete the schedules that use it"),
    db: AsyncSession = Depends(get_db),
):
    """Delete a playlist and its items."""
    await _get_playlist(db, playlist_id)
    jobs = (await db.execute(
        select(ScheduledJob).where(
            ScheduledJob.target_type == "playlist", ScheduledJob.jellyfin_item_id == playlist_id
        )
    )).scalars().all()
    in_use = [job for job in jobs if job.is_recurring or job.status in ("pending", "running")]
    if in_use and not force:
        names = ", ".join(f'"{job.name}"' for job in in_use)
        raise HTTPException(status_code=409, detail=f"This playlist is used by scheduled playback: {names}")
    for job in in_use:
        await _delete_job(db, job.id)
    await db.delete(await _get_playlist(db, playlist_id))
    await db.commit()


@app.post("/api/playlists/{playlist_id}/items", response_model=PlaylistResponse)
async def add_item_to_playlist(playlist_id: str, data: PlaylistItemCreate, db: AsyncSession = Depends(get_db)):
    """Add a movie or episode to a playlist."""
    if data.item_type in ("Series", "Season"):
        raise HTTPException(
            status_code=400, detail=f"Pick an episode to add. A whole {data.item_type.lower()} cannot be queued."
        )
    pl = await _get_playlist(db, playlist_id)
    cfg = await get_active_settings(db)
    pl.items.append(PlaylistItem(
        jellyfin_item_id=data.jellyfin_item_id,
        media_provider=cfg["media_provider"],
        name=data.name,
        item_type=data.item_type,
        image_tag=data.image_tag,
        runtime_minutes=data.runtime_minutes,
        order=max((item.order for item in pl.items), default=-1) + 1,
    ))
    await db.commit()
    return _format_playlist(pl)


@app.delete("/api/playlists/{playlist_id}/items/{item_id}", response_model=PlaylistResponse)
async def remove_item_from_playlist(playlist_id: str, item_id: str, db: AsyncSession = Depends(get_db)):
    """Remove an item from a playlist."""
    pl = await _get_playlist(db, playlist_id)
    pl.items = [item for item in pl.items if item.id != item_id]
    for idx, item in enumerate(pl.items):
        item.order = idx
    await db.commit()
    return _format_playlist(pl)


@app.post("/api/playlists/{playlist_id}/reorder", response_model=PlaylistResponse)
async def reorder_playlist_items(playlist_id: str, data: PlaylistReorderRequest, db: AsyncSession = Depends(get_db)):
    """Reorder items in a playlist. Items that are not mentioned keep their order at the end."""
    pl = await _get_playlist(db, playlist_id)
    rank = {item_id: idx for idx, item_id in enumerate(data.item_ids)}
    pl.items.sort(key=lambda item: rank.get(item.id, len(rank)))
    for idx, item in enumerate(pl.items):
        item.order = idx
    await db.commit()
    return _format_playlist(pl)


# --- Scheduling Endpoints ---
def _format_job(job: ScheduledJob, tz: ZoneInfo) -> ScheduleResponse:
    fields = {name: getattr(job, name) for name in ScheduleResponse.model_fields if hasattr(job, name)}
    fields["created_at"] = sched.to_local(job.created_at.replace(tzinfo=timezone.utc).timestamp(), tz)
    fields["scheduled_timestamp"] = sched.to_timestamp(job.scheduled_time, tz)
    upcoming = sched.next_run(job, tz)
    if upcoming:
        fields["next_run_timestamp"] = int(upcoming.timestamp())
        fields["next_run_at"] = sched.to_local(upcoming.timestamp(), tz)
    if job.turn_off_at:
        fields["turn_off_timestamp"] = sched.to_timestamp(job.turn_off_at, tz)
    if job.last_run_ts:
        fields["last_run_timestamp"] = job.last_run_ts
        fields["last_run_at"] = sched.to_local(job.last_run_ts, tz)

    run = sched.active_run(job.id)
    if run:
        for name in (
            "stage", "stage_message", "attempts", "warning", "now_playing", "position_seconds", "duration_seconds",
        ):
            fields[name] = getattr(run, name)
        if run.turn_off_ts:
            fields["turn_off_timestamp"] = run.turn_off_ts
            fields["turn_off_at"] = sched.to_local(run.turn_off_ts, tz)
    return ScheduleResponse(**fields)


async def _get_job(db: AsyncSession, job_id: str) -> ScheduledJob:
    job = await db.get(ScheduledJob, job_id, populate_existing=True)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


async def _get_timezone(db: AsyncSession) -> ZoneInfo:
    return get_timezone(await get_active_settings(db))


async def _arm_or_undo(db: AsyncSession, job: ScheduledJob, tz: ZoneInfo, before: dict) -> None:
    """Set the timer for a saved change, or put the old values back if that is impossible."""
    try:
        await sched.arm_job(job, tz)
    except Exception as e:
        logger.error(f"Could not set the timer of job {job.id}: {e}")
        for key, value in before.items():
            setattr(job, key, value)
        await db.commit()
        if isinstance(e, sched.SchedulerUnavailableError):
            raise
        raise HTTPException(status_code=500, detail="The timer could not be set, so nothing was changed")


def _check_in_future(scheduled_time, tz: ZoneInfo) -> None:
    if sched.to_timestamp(scheduled_time, tz) <= time.time():
        raise HTTPException(status_code=400, detail="Scheduled time must be in the future")


def _as_local(value, tz: ZoneInfo):
    return sched.to_local(value.timestamp(), tz) if value.tzinfo else value


async def _look_up_runtime(job: ScheduledJob, item_ids: list[str], cfg: dict) -> None:
    """Best effort: note the runtime, and warn right away about items that are already gone."""
    try:
        items, job.warning = await asyncio.wait_for(sched.find_items(get_media_provider(cfg), item_ids), 5)
    except sched.UnplayableError as e:
        job.warning = str(e)
    except Exception as e:
        logger.warning(f"Could not look up the runtime of '{job.name}': {type(e).__name__}: {e}")
    else:
        if all(item.runtime for item in items):
            job.runtime_minutes = sum(item.runtime for item in items) // 60


@app.post("/api/schedule", response_model=ScheduleResponse, status_code=201)
async def create_schedule(data: ScheduleCreate):
    """Create a new scheduled playback job (one-time or recurring)."""
    cfg = await load_config()
    tz = get_timezone(cfg)
    is_once = data.schedule_type == "once"
    if is_once:
        scheduled_time = _as_local(data.scheduled_time, tz)
        _check_in_future(scheduled_time, tz)
    else:
        days = None if data.schedule_type == "daily" else data.days_of_week
        scheduled_time = sched.next_occurrence(data.time_of_day, days, tz, time.time()).replace(tzinfo=None)

    job = ScheduledJob(
        name=data.name,
        target_type=data.target_type,
        jellyfin_item_id=data.jellyfin_item_id,
        item_type=data.item_type,
        image_tag=data.image_tag,
        media_provider=cfg["media_provider"],
        scheduled_time=scheduled_time,
        schedule_type=data.schedule_type,
        days_of_week=data.days_of_week if data.schedule_type in ("weekly", "custom_days") else None,
        time_of_day=None if is_once else data.time_of_day,
        auto_turn_off=data.auto_turn_off,
        audio_language=data.audio_language,
        subtitle_enabled=data.subtitle_enabled,
        subtitle_language=data.subtitle_language,
        status="pending",
    )
    async with AsyncSessionLocal() as session:
        if job.target_type == "playlist" and await session.get(Playlist, job.jellyfin_item_id) is None:
            raise HTTPException(status_code=400, detail="This playlist does not exist")
        try:
            item_ids = await sched.get_item_ids(session, job)
        except sched.UnplayableError as e:
            item_ids, job.warning = [], str(e)
    if item_ids:
        await _look_up_runtime(job, item_ids, cfg)

    async with AsyncSessionLocal() as session:
        session.add(job)
        await session.commit()
        try:
            await sched.arm_job(job, tz)
        except Exception as e:
            logger.error(f"Could not set the timer of new job '{job.name}': {e}")
            await session.delete(job)
            await session.commit()
            raise HTTPException(
                status_code=503, detail="The scheduler is not running, so the schedule was not saved. Try again shortly."
            )
    return _format_job(job, tz)


@app.get("/api/schedule", response_model=list[ScheduleResponse])
async def list_schedules(db: AsyncSession = Depends(get_db)):
    """List all scheduled jobs."""
    tz = await _get_timezone(db)
    result = await db.execute(
        select(ScheduledJob).order_by(ScheduledJob.scheduled_time.asc())
    )
    return [_format_job(job, tz) for job in result.scalars().all()]


@app.put("/api/schedule/{job_id}", response_model=ScheduleResponse)
async def update_schedule(job_id: str, data: ScheduleUpdate, db: AsyncSession = Depends(get_db)):
    """Update and reschedule an existing job. Only the fields that are present change."""
    job = await _get_job(db, job_id)
    if sched.active_run(job_id):
        raise HTTPException(status_code=409, detail="This schedule is playing right now. Stop it before editing.")
    tz = await _get_timezone(db)
    clearable = {"audio_language", "subtitle_enabled", "subtitle_language"}
    changes = {
        key: value for key, value in data.model_dump(exclude_unset=True).items()
        if value is not None or key in clearable
    }
    timing = {"scheduled_time", "schedule_type", "days_of_week", "time_of_day"}
    if timing.intersection(changes):
        changes.update(_merge_timing(job, changes, tz))
        changes.update(status="pending", error_message=None, warning=None)
        if any(changes[key] != getattr(job, key) for key in timing):
            changes["skip_next"] = False

    before = {key: getattr(job, key) for key in changes}
    for key, value in changes.items():
        setattr(job, key, value)
    await db.commit()
    if "status" in changes:
        await _arm_or_undo(db, job, tz, before)
    return _format_job(job, tz)


def _merge_timing(job: ScheduledJob, changes: dict, tz: ZoneInfo) -> dict:
    """The complete, validated timing of a job after an edit."""
    schedule_type = changes.get("schedule_type", job.schedule_type)
    if schedule_type == "once":
        scheduled_time = changes.get("scheduled_time") or (None if job.is_recurring else job.scheduled_time)
        if scheduled_time is None:
            raise invalid("scheduled_time", "Pick a date and time for a one-time schedule")
        scheduled_time = _as_local(scheduled_time, tz)
        _check_in_future(scheduled_time, tz)
        return {
            "schedule_type": "once", "scheduled_time": scheduled_time, "days_of_week": None, "time_of_day": None,
        }

    time_of_day = changes.get("time_of_day") or job.time_of_day
    if not time_of_day:
        raise invalid("time_of_day", "Pick a time of day for a repeating schedule")
    days = None if schedule_type == "daily" else (changes.get("days_of_week", job.days_of_week) or "")
    if days == "":
        raise invalid("days_of_week", "Pick at least one day of the week")
    try:
        upcoming = sched.next_occurrence(time_of_day, days, tz, time.time())
    except ValueError as e:
        raise invalid("time_of_day", str(e))
    return {
        "schedule_type": schedule_type,
        "scheduled_time": upcoming.replace(tzinfo=None),
        "days_of_week": days,
        "time_of_day": time_of_day,
    }


@app.delete("/api/schedule/{job_id}", status_code=204)
async def delete_schedule(
    job_id: str,
    stop: bool = Query(False, description="Also stop the player if it is playing"),
    db: AsyncSession = Depends(get_db),
):
    """Cancel and delete a scheduled job. Never puts the TV to sleep."""
    await _get_job(db, job_id)
    await _delete_job(db, job_id, stop)


async def _delete_job(db: AsyncSession, job_id: str, stop_player: bool = False) -> None:
    await db.commit()  # End the read, as stopping a player can take a while
    await sched.disarm_job(job_id)
    await sched.stop_run(job_id, "The schedule was deleted", stop_player=stop_player)
    job = await db.get(ScheduledJob, job_id, populate_existing=True)
    if job:
        await db.delete(job)
    await db.execute(update(JobRun).where(JobRun.job_id == job_id).values(job_id=None))
    await db.commit()


@app.post("/api/schedule/{job_id}/enabled", response_model=ScheduleResponse)
async def set_schedule_enabled(job_id: str, data: ScheduleEnabledRequest, db: AsyncSession = Depends(get_db)):
    """Turn a schedule on or off without deleting it."""
    job = await _get_job(db, job_id)
    tz = await _get_timezone(db)
    if data.enabled and not job.is_recurring and job.status == "pending":
        _check_in_future(job.scheduled_time, tz)
    before = {"enabled": job.enabled, "skip_next": job.skip_next}
    job.enabled = data.enabled
    if not data.enabled:
        job.skip_next = False
    await db.commit()
    await _arm_or_undo(db, job, tz, before)
    return _format_job(job, tz)


@app.post("/api/schedule/{job_id}/skip-next", response_model=ScheduleResponse)
async def skip_next_run(job_id: str, data: ScheduleSkipRequest, db: AsyncSession = Depends(get_db)):
    """Leave out the next run of a recurring schedule."""
    job = await _get_job(db, job_id)
    if not job.is_recurring:
        raise HTTPException(
            status_code=409, detail="Only repeating schedules can skip a run. Turn this one off instead."
        )
    job.skip_next = data.skip
    await db.commit()
    return _format_job(job, await _get_timezone(db))


@app.post("/api/schedule/{job_id}/run", response_model=ScheduleResponse, status_code=202)
async def run_schedule_now(job_id: str, db: AsyncSession = Depends(get_db)):
    """Play a job right now, or retry one that failed."""
    job = await _get_job(db, job_id)
    failed = job.last_run_status in ("failed", "missed") or job.status in ("failed", "missed")
    await db.commit()
    try:
        await sched.start_run(job_id, "retry" if failed else "manual")
    except sched.JobRunningError:
        raise HTTPException(status_code=409, detail="This schedule is already playing")
    except sched.JobNotFoundError:
        raise HTTPException(status_code=404, detail="Job not found")
    return _format_job(await _get_job(db, job_id), await _get_timezone(db))


@app.post("/api/schedule/{job_id}/stop", response_model=ScheduleResponse)
async def stop_schedule(
    job_id: str, data: ScheduleStopRequest | None = None, db: AsyncSession = Depends(get_db)
):
    """Stop a running job and its player, optionally putting the TV to sleep."""
    await _get_job(db, job_id)
    await db.commit()
    sleep_tv = data.sleep_tv if data else False
    if not await sched.stop_run(job_id, "Stopped by the user", stop_player=True, sleep_tv=sleep_tv):
        raise HTTPException(status_code=409, detail="This schedule is not playing right now")
    _tv_status.clear()
    return _format_job(await _get_job(db, job_id), await _get_timezone(db))


# --- History ---
@app.get("/api/history", response_model=list[JobRunResponse])
async def list_history(
    limit: int = Query(50, ge=1, le=sched.HISTORY_LIMIT),
    job_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Past and current runs, newest first."""
    tz = await _get_timezone(db)
    query = select(JobRun).order_by(JobRun.started_ts.desc()).limit(limit)
    if job_id:
        query = query.where(JobRun.job_id == job_id)
    return [
        JobRunResponse(
            id=run.id,
            job_id=run.job_id,
            job_name=run.job_name,
            trigger=run.trigger,
            status=run.status,
            stage=run.stage,
            attempts=run.attempts,
            message=run.message,
            media_provider=run.media_provider,
            scheduled_for=sched.to_local(run.scheduled_ts, tz) if run.scheduled_ts else None,
            started_at=sched.to_local(run.started_ts, tz),
            started_timestamp=run.started_ts,
            finished_at=sched.to_local(run.finished_ts, tz) if run.finished_ts else None,
            finished_timestamp=run.finished_ts,
        )
        for run in (await db.execute(query)).scalars()
    ]


# --- Play Now (Immediate) ---
@app.post("/api/play-now", response_model=PlayNowResponse, status_code=202)
async def play_now(data: PlayNowRequest):
    """Start playing items on the TV. Progress shows up in the schedule list."""
    return await _start_instant_job(ScheduledJob(
        name=data.name or "Play now",
        target_type="media",
        jellyfin_item_id=data.item_ids[0],
        item_ids=json.dumps(data.item_ids) if len(data.item_ids) > 1 else None,
        item_type=data.item_type,
        image_tag=data.image_tag,
        auto_turn_off=data.auto_turn_off,
        audio_language=data.audio_language,
        subtitle_enabled=data.subtitle_enabled,
        subtitle_language=data.subtitle_language,
    ))


@app.post("/api/playlists/{playlist_id}/play-now", response_model=PlayNowResponse, status_code=202)
async def play_playlist_now(playlist_id: str, data: PlaylistPlayRequest | None = None):
    """Start playing an entire playlist on the TV."""
    data = data or PlaylistPlayRequest()
    async with AsyncSessionLocal() as session:
        pl = await _get_playlist(session, playlist_id)
    if not pl.items:
        raise HTTPException(status_code=400, detail="The playlist is empty")
    runtimes = [item.runtime_minutes for item in pl.items]
    return await _start_instant_job(ScheduledJob(
        name=pl.name,
        target_type="playlist",
        jellyfin_item_id=pl.id,
        item_type="Playlist",
        runtime_minutes=sum(runtimes) if all(runtimes) else None,
        **data.model_dump(),
    ))


async def _start_instant_job(job: ScheduledJob) -> PlayNowResponse:
    async with AsyncSessionLocal() as session:
        cfg = await get_active_settings(session)
        tz = get_timezone(cfg)
        job.media_provider = cfg["media_provider"]
        job.scheduled_time = sched.to_local(time.time(), tz)
        job.schedule_type = "once"
        job.status = "running"
        session.add(job)
        await session.commit()
        try:
            await sched.start_run(job.id, "manual")
        except Exception:
            await session.delete(job)
            await session.commit()
            raise
        await session.refresh(job)
    return PlayNowResponse(
        message=f"Starting '{job.name}' on the TV",
        job_id=job.id,
        status="running",
        turn_off_at=job.turn_off_at,
        turn_off_timestamp=sched.to_timestamp(job.turn_off_at, tz) if job.turn_off_at else None,
    )


# --- Media Image Proxy ---
@app.get("/api/image/{item_id}")
async def get_image(item_id: str, tag: str | None = None):
    """Proxy media item images from the active provider (Jellyfin or Plex) to avoid CORS."""
    media = get_media_provider(await load_config())
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            resp = await http.get(media.get_image_url(item_id, image_tag=tag), headers=media.get_image_headers())
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        logger.warning(f"Could not fetch the image of {item_id}: {type(e).__name__}")
        raise HTTPException(status_code=502, detail=f"{media.name} could not be reached")
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="Image not found")
    content_type = resp.headers.get("content-type", "image/jpeg")
    if resp.status_code != 200 or not content_type.startswith("image/"):
        raise HTTPException(status_code=502, detail=f"{media.name} did not return an image (HTTP {resp.status_code})")
    return Response(
        content=resp.content,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )
