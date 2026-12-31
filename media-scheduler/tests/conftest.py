"""
Shared test setup. Runs before any app module is imported so tests can never read the real
.env, touch real data, or contact the real TV and media servers.

Run from media-scheduler/:  python -m pytest tests -q
"""
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="media-scheduler-tests-")
os.environ.update(
    MEDIA_SCHEDULER_DATA_DIR=_TMP,
    APPDATA=_TMP,
    HOME=_TMP,
    DATABASE_URL=f"sqlite+aiosqlite:///{Path(_TMP, 'scheduler.db').as_posix()}",
    TV_IP="",
    TV_DEVICE_NAME="Test TV",
    JELLYFIN_URL="http://127.0.0.1:9",
    JELLYFIN_API_KEY="test-key",
    JELLYFIN_USER_ID="",
    PLEX_URL="",
    PLEX_TOKEN="",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
