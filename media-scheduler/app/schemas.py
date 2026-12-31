import re
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator, BaseModel, Field, StringConstraints, field_validator, model_validator,
)

from app.tv_controller import is_valid_host

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

ScheduleType = Literal["once", "daily", "weekly", "custom_days"]
ProviderName = Literal["plex", "jellyfin"]
NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def normalise_time_of_day(value: str) -> str:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise ValueError("must be a 24-hour time such as 20:30")
    return f"{int(match[1]):02d}:{match[2]}"


def normalise_days(value: str) -> str:
    """'Sat, fri,fri' -> 'fri,sat'."""
    days = {day.strip().lower() for day in value.split(",") if day.strip()}
    unknown = sorted(days.difference(WEEKDAYS))
    if unknown:
        raise ValueError(f"unknown day '{unknown[0]}'; use {', '.join(WEEKDAYS)}")
    return ",".join(day for day in WEEKDAYS if day in days)


def _validate_timezone(value: str) -> str:
    value = value.strip()
    try:
        ZoneInfo(value)
    except Exception:
        raise ValueError(f"'{value}' is not a known time zone") from None
    return value


TimeOfDay = Annotated[str, AfterValidator(normalise_time_of_day)]
DaysOfWeek = Annotated[str, AfterValidator(normalise_days)]
Port = Annotated[int, Field(ge=1, le=65535)]


# --- Playlists ---
class PlaylistItemCreate(BaseModel):
    jellyfin_item_id: NonEmptyStr
    name: str
    item_type: str = "Movie"  # Movie, Episode
    image_tag: str | None = None
    runtime_minutes: int | None = None

class PlaylistItemResponse(BaseModel):
    id: str
    playlist_id: str
    jellyfin_item_id: str
    name: str
    item_type: str
    image_tag: str | None
    runtime_minutes: int | None
    order: int
    created_at: datetime
    media_provider: str | None = None
    available: bool | None = None  # Only filled in when a library check was requested
    
    model_config = {"from_attributes": True}

class PlaylistCreate(BaseModel):
    name: NonEmptyStr
    description: str | None = None

class PlaylistUpdate(BaseModel):
    name: NonEmptyStr | None = None
    description: str | None = None

class PlaylistResponse(BaseModel):
    id: str
    name: str
    description: str | None
    created_at: datetime
    items_count: int = 0
    total_runtime_minutes: int = 0
    items: list[PlaylistItemResponse] = []
    
    model_config = {"from_attributes": True}

class PlaylistReorderRequest(BaseModel):
    item_ids: list[str]

class PlaylistPlayRequest(BaseModel):
    auto_turn_off: bool = True
    audio_language: str | None = None
    subtitle_enabled: bool | None = None
    subtitle_language: str | None = None

# --- Schedule ---
class ScheduleCreate(BaseModel):
    name: NonEmptyStr
    target_type: Literal["media", "playlist"] = "media"
    jellyfin_item_id: NonEmptyStr  # Media item ID (any provider) or playlist ID
    item_type: str = "Movie"  # Movie, Episode, Series, Playlist
    image_tag: str | None = None
    scheduled_time: datetime | None = None  # Used for "once"
    
    # Recurrence configuration
    schedule_type: ScheduleType = "once"
    days_of_week: DaysOfWeek | None = None  # e.g. "fri,sat"
    time_of_day: TimeOfDay | None = None  # e.g. "20:30"
    auto_turn_off: bool = True  # Auto-turn off TV after playback finishes

    # Optional Track Preferences
    audio_language: str | None = None
    subtitle_enabled: bool | None = None
    subtitle_language: str | None = None

    @model_validator(mode="after")
    def _check_recurrence(self):
        if self.schedule_type == "once":
            if self.scheduled_time is None:
                raise ValueError("Pick a date and time for a one-time schedule")
            return self
        if self.time_of_day is None:
            raise ValueError("Pick a time of day for a repeating schedule")
        if self.schedule_type != "daily" and not self.days_of_week:
            raise ValueError("Pick at least one day of the week")
        return self

class ScheduleUpdate(BaseModel):
    name: NonEmptyStr | None = None
    scheduled_time: datetime | None = None
    schedule_type: ScheduleType | None = None
    days_of_week: DaysOfWeek | None = None
    time_of_day: TimeOfDay | None = None
    auto_turn_off: bool | None = None
    audio_language: str | None = None
    subtitle_enabled: bool | None = None
    subtitle_language: str | None = None

class ScheduleEnabledRequest(BaseModel):
    enabled: bool

class ScheduleSkipRequest(BaseModel):
    skip: bool

class ScheduleStopRequest(BaseModel):
    sleep_tv: bool = False

class ScheduleResponse(BaseModel):
    id: str
    name: str
    target_type: str
    jellyfin_item_id: str
    item_type: str
    image_tag: str | None
    media_provider: str | None = None
    scheduled_time: datetime
    scheduled_timestamp: int
    schedule_type: str
    days_of_week: str | None
    time_of_day: str | None
    enabled: bool
    skip_next: bool
    next_run_at: datetime | None = None  # When it will next really play (honours skip_next)
    next_run_timestamp: int | None = None
    auto_turn_off: bool
    status: str
    error_message: str | None
    warning: str | None = None
    started_at: datetime | None = None
    turn_off_at: datetime | None = None
    turn_off_timestamp: int | None = None
    runtime_minutes: int | None = None
    audio_language: str | None = None
    subtitle_enabled: bool | None = None
    subtitle_language: str | None = None
    created_at: datetime

    # Live progress, only while running
    stage: str | None = None
    stage_message: str | None = None
    attempts: int = 0
    now_playing: str | None = None
    position_seconds: int | None = None
    duration_seconds: int | None = None

    # Outcome of the most recent run
    last_run_status: str | None = None
    last_run_error: str | None = None
    last_run_at: datetime | None = None
    last_run_timestamp: int | None = None

class JobRunResponse(BaseModel):
    id: str
    job_id: str | None
    job_name: str
    trigger: str
    status: str
    stage: str | None
    attempts: int
    message: str | None
    media_provider: str | None
    scheduled_for: datetime | None
    started_at: datetime
    started_timestamp: int
    finished_at: datetime | None
    finished_timestamp: int | None

# --- Media ---
class MediaSearchResult(BaseModel):
    id: str
    name: str
    type: str
    year: int | None = None
    overview: str | None = None
    runtime_minutes: int | None = None
    image_tag: str | None = None
    genres: list[str] = []

class EpisodeResult(BaseModel):
    id: str
    name: str
    season_number: int | None = None
    episode_number: int | None = None
    overview: str | None = None
    runtime_minutes: int | None = None
    image_tag: str | None = None

class SeasonResult(BaseModel):
    id: str
    name: str
    season_number: int | None = None
    image_tag: str | None = None

# --- TV & ADB Status ---
class TVStatus(BaseModel):
    session_found: bool
    session_id: str | None = None
    device_name: str | None = None
    is_active: bool = False
    adb_state: str = "offline"  # device, unauthorized, offline, cannot_connect, not_configured
    adb_reachable: bool = False
    adb_message: str = ""
    configured_tv_ip: str = ""
    configured_tv_name: str = ""
    tv_type: str = "android"
    media_provider: str = "jellyfin"
    screen_on: bool | None = None
    playback_state: str = "unknown"  # playing, buffering, paused, idle, unknown
    now_playing: str | None = None
    checked_timestamp: int = 0
    # A TV seen at another address while the configured one is unreachable
    suggested_tv_ip: str | None = None
    suggested_tv_name: str | None = None

class ADBConnectRequest(BaseModel):
    ip: str | None = None
    port: Port | None = None

    @field_validator("ip")
    @classmethod
    def _check_ip(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if value and not is_valid_host(value):
            raise ValueError(f"'{value}' is not a valid address")
        return value or None

class ADBStatusResponse(BaseModel):
    configured_ip: str
    configured_port: int
    state: str  # device, unauthorized, offline, cannot_connect, not_configured
    is_ready: bool
    message: str
    raw_output: str | None = None

# --- Jellyfin Settings & Diagnostic Schemas ---
class JellyfinUser(BaseModel):
    id: str
    name: str
    is_admin: bool = False
    has_password: bool = False

class JellyfinTestResponse(BaseModel):
    connected: bool
    server_name: str | None = None
    version: str | None = None
    id: str | None = None
    users: list[JellyfinUser] = []
    error: str | None = None

# --- Plex Schemas ---
class PlexLibrary(BaseModel):
    key: str
    title: str
    type: str

class PlexTestResponse(BaseModel):
    connected: bool
    server_name: str | None = None
    version: str | None = None
    libraries: list[PlexLibrary] = []
    error: str | None = None

# --- Samsung TV Schemas ---
class SamsungTVStatus(BaseModel):
    state: str  # "on", "standby", "offline", "not_configured", "error"
    is_ready: bool = False
    message: str = ""
    configured_ip: str = ""
    configured_mac: str = ""
    device_name: str | None = None
    model: str | None = None
    token: str | None = None

class SamsungWakeRequest(BaseModel):
    ip: str | None = None
    mac: str | None = None

class SamsungLaunchRequest(BaseModel):
    app_id: str | None = None

class SamsungKeyRequest(BaseModel):
    key: str

# --- Settings ---
class SettingsUpdate(BaseModel):
    # Jellyfin
    jellyfin_url: str | None = None
    jellyfin_api_key: str | None = None
    jellyfin_user_id: str | None = None
    # Android TV
    tv_device_name: str | None = None
    tv_ip: str | None = None
    adb_port: Port | None = None
    # Plex
    plex_url: str | None = None
    plex_token: str | None = None
    plex_client_id: str | None = None
    plex_player_ip: str | None = None
    # Samsung TV
    samsung_tv_ip: str | None = None
    samsung_tv_mac: str | None = None
    samsung_app_id: str | None = None
    samsung_ws_token: str | None = None
    # Provider selection
    media_provider: ProviderName | None = None
    tv_type: Literal["android", "samsung"] | None = None
    # Behaviour
    app_timezone: Annotated[str, AfterValidator(_validate_timezone)] | None = None
    pause_limit_minutes: Annotated[int, Field(ge=5, le=720)] | None = None

class SettingsResponse(BaseModel):
    # Jellyfin
    jellyfin_url: str
    jellyfin_api_key: str
    jellyfin_user_id: str
    jellyfin_connected: bool = False
    jellyfin_users: list[JellyfinUser] = []
    # Android TV
    tv_device_name: str
    tv_ip: str
    adb_port: int
    adb_state: str = "offline"
    adb_is_ready: bool = False
    adb_message: str = ""
    # Plex
    plex_url: str = ""
    plex_token: str = ""
    plex_client_id: str = ""
    plex_player_ip: str = ""
    # Samsung TV
    samsung_tv_ip: str = ""
    samsung_tv_mac: str = ""
    samsung_app_id: str = ""
    # Provider selection
    media_provider: str = "jellyfin"
    tv_type: str = "android"
    # Behaviour
    app_timezone: str
    pause_limit_minutes: int

# --- Play Now ---
class PlayNowRequest(BaseModel):
    item_ids: Annotated[list[NonEmptyStr], Field(min_length=1)]
    auto_turn_off: bool = True
    name: str | None = None
    item_type: str = "Movie"
    image_tag: str | None = None
    audio_language: str | None = None
    subtitle_enabled: bool | None = None
    subtitle_language: str | None = None

class PlayNowResponse(BaseModel):
    message: str
    job_id: str
    status: str
    turn_off_at: datetime | None = None
    turn_off_timestamp: int | None = None

# --- Health ---
class HealthResponse(BaseModel):
    status: str  # "ok" | "degraded"
    detail: str | None = None  # What is wrong, when degraded
    version: str
    scheduler_running: bool
    database_ok: bool
    timezone: str
    server_timestamp: int
    active_job_id: str | None = None
    scheduled_jobs: int
