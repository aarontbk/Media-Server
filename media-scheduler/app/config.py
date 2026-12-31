import os
import sys
import json
import logging
import tempfile
from pydantic_settings import BaseSettings
from functools import lru_cache
from zoneinfo import ZoneInfo
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

INTEGER_SETTINGS = {"adb_port", "pause_limit_minutes"}
REQUIRED_SETTINGS = {"media_provider", "tv_type", "app_timezone"}  # Have no meaningful blank value

def get_data_dir() -> str:
    """Get persistent data directory.
    - MEDIA_SCHEDULER_DATA_DIR, when set
    - If running in Docker / Linux with /data mounted: /data
    - If running as Windows executable or desktop app: %APPDATA%/MediaScheduler/data or ./data
    """
    override = os.environ.get("MEDIA_SCHEDULER_DATA_DIR")
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    if os.path.exists("/data") and os.access("/data", os.W_OK):
        return "/data"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            path = os.path.join(appdata, "MediaScheduler", "data")
            os.makedirs(path, exist_ok=True)
            return path
    os.makedirs("data", exist_ok=True)
    return "data"

def get_db_url(filename: str) -> str:
    """SQLAlchemy URL of a SQLite file in the data directory."""
    return "sqlite+aiosqlite:///" + os.path.join(get_data_dir(), filename).replace("\\", "/")

CONFIG_JSON_PATH = os.path.join(get_data_dir(), "config.json")

class Settings(BaseSettings):
    # Jellyfin
    jellyfin_url: str = "http://localhost:8096"
    jellyfin_api_key: str = ""
    jellyfin_user_id: str = ""
    
    # TV Target (Android TV / ADB)
    tv_device_name: str = "Living Room TV"
    tv_ip: str = ""
    adb_port: int = 5555
    
    # Plex Media Server
    plex_url: str = ""
    plex_token: str = ""
    plex_client_id: str = ""       # Plex player machine identifier
    plex_player_ip: str = ""       # IP of the Plex player on LAN
    
    # Samsung Smart TV (Tizen)
    samsung_tv_ip: str = ""
    samsung_tv_mac: str = ""       # MAC address for Wake-on-LAN
    samsung_app_id: str = ""       # Tizen app ID to launch
    samsung_ws_token: str = ""     # WebSocket pairing token (persisted after first pair)
    
    # Provider selection
    media_provider: str = "jellyfin"   # "jellyfin" | "plex"
    tv_type: str = "android"           # "android" | "samsung"
    
    # Timezone
    app_timezone: str = "Asia/Jerusalem"
    
    # How long the TV may stay paused before it is put to sleep
    pause_limit_minutes: int = 60
    
    # Database
    database_url: str = get_db_url("scheduler.db")
    
    # Server
    host: str = "0.0.0.0"
    port: int = 8081
    
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

@lru_cache
def get_settings() -> Settings:
    return Settings()

def _json_config_paths() -> list[str]:
    if os.environ.get("MEDIA_SCHEDULER_DATA_DIR"):
        return [CONFIG_JSON_PATH]
    return [CONFIG_JSON_PATH, "data/config.json", "/data/config.json"]

def _read_json_config() -> dict:
    """Read persistent JSON config if it exists."""
    for path in _json_config_paths():
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Error reading {path}: {e}")
    return {}

def _write_json_config(config_data: dict) -> None:
    """Persist settings to JSON file, replacing it in one step so it is never half-written."""
    for path in _json_config_paths():
        temp_path = None
        try:
            dir_name = os.path.dirname(path) or "."
            os.makedirs(dir_name, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=dir_name)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(config_data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, path)
            break
        except Exception as e:
            logger.warning(f"Could not write {path}: {e}")
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

def _apply_setting(config: dict, key: str, value) -> None:
    if key in INTEGER_SETTINGS:
        try:
            config[key] = int(value)
        except (ValueError, TypeError):
            logger.warning(f"Ignoring invalid value for {key}: {value!r}")
    elif str(value).strip() or key not in REQUIRED_SETTINGS:
        config[key] = str(value).strip()

async def get_active_settings(db: AsyncSession | None = None) -> dict:
    """Get merged configuration from SQLite system_settings table, /data/config.json, and .env defaults."""
    env = get_settings()
    config = {
        "jellyfin_url": env.jellyfin_url,
        "jellyfin_api_key": env.jellyfin_api_key,
        "jellyfin_user_id": env.jellyfin_user_id,
        "tv_device_name": env.tv_device_name,
        "tv_ip": env.tv_ip,
        "adb_port": env.adb_port,
        "app_timezone": env.app_timezone,
        "pause_limit_minutes": env.pause_limit_minutes,
        # Plex
        "plex_url": env.plex_url,
        "plex_token": env.plex_token,
        "plex_client_id": env.plex_client_id,
        "plex_player_ip": env.plex_player_ip,
        # Samsung
        "samsung_tv_ip": env.samsung_tv_ip,
        "samsung_tv_mac": env.samsung_tv_mac,
        "samsung_app_id": env.samsung_app_id,
        "samsung_ws_token": env.samsung_ws_token,
        # Provider selection
        "media_provider": env.media_provider,
        "tv_type": env.tv_type,
    }
    
    # Layer 1: Persistent JSON config
    for key, value in _read_json_config().items():
        if key in config and value is not None and str(value).strip():
            _apply_setting(config, key, value)
    
    # Layer 2: SQLite database (authoritative if present, even when a value was cleared)
    if db is not None:
        from app.models import SystemSetting
        for row in (await db.execute(select(SystemSetting))).scalars():
            if row.key in config:
                _apply_setting(config, row.key, row.value)
            
    return config

def get_timezone(cfg: dict) -> ZoneInfo:
    """The configured application time zone, or the default when the value is unusable."""
    for name in (cfg.get("app_timezone"), get_settings().app_timezone, "Asia/Jerusalem"):
        try:
            return ZoneInfo(name)
        except Exception:
            logger.warning(f"Unusable time zone {name!r}, trying the next default")
    return ZoneInfo("UTC")

async def save_active_settings(db: AsyncSession, updates: dict) -> dict:
    """
    Save updated configuration to SQLite system_settings table and mirror it to config.json.
    None means "not supplied"; an empty string clears the value. Raises if it cannot be saved.
    """
    from app.models import SystemSetting
    
    try:
        for key, value in updates.items():
            if value is None:
                continue
            str_val = str(value).strip()
            row = await db.get(SystemSetting, key)
            if row:
                row.value = str_val
            else:
                db.add(SystemSetting(key=key, value=str_val))
        await db.commit()
    except Exception as e:
        logger.error(f"Failed to commit settings to SQLite: {e}")
        await db.rollback()
        raise

    current_cfg = await get_active_settings(db)
    _write_json_config(current_cfg)
    return current_cfg
