"""Schema migration from the previous release, database settings and stored configuration."""
import json
import os
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import config, database, main
from app import scheduler as sched
from app.config import get_active_settings, save_active_settings
from app.models import Playlist, PlaylistItem, ScheduledJob
from test_core_support import world  # noqa: F401

# The tables as version 1.2 left them on the server
OLD_SCHEMA = """
CREATE TABLE scheduled_jobs (
    id VARCHAR(36) NOT NULL, name VARCHAR(255) NOT NULL, jellyfin_item_id VARCHAR(64) NOT NULL,
    item_type VARCHAR(32) NOT NULL, image_tag VARCHAR(64), scheduled_time DATETIME NOT NULL,
    status VARCHAR(32) NOT NULL, error_message TEXT, apscheduler_job_id VARCHAR(64),
    created_at DATETIME NOT NULL, target_type VARCHAR(32) DEFAULT 'media',
    schedule_type VARCHAR(32) DEFAULT 'once', days_of_week VARCHAR(64), time_of_day VARCHAR(16),
    auto_turn_off BOOLEAN DEFAULT 1, started_at DATETIME, turn_off_at DATETIME, runtime_minutes INTEGER,
    audio_language VARCHAR(32), subtitle_enabled BOOLEAN, subtitle_language VARCHAR(32), PRIMARY KEY (id));
CREATE TABLE playlists (
    id VARCHAR(36) NOT NULL, name VARCHAR(255) NOT NULL, description TEXT, created_at DATETIME NOT NULL,
    PRIMARY KEY (id));
CREATE TABLE playlist_items (
    id VARCHAR(36) NOT NULL, playlist_id VARCHAR(36) NOT NULL, jellyfin_item_id VARCHAR(64) NOT NULL,
    name VARCHAR(255) NOT NULL, item_type VARCHAR(32) NOT NULL, image_tag VARCHAR(64),
    runtime_minutes INTEGER, "order" INTEGER NOT NULL, created_at DATETIME NOT NULL, PRIMARY KEY (id),
    FOREIGN KEY(playlist_id) REFERENCES playlists (id) ON DELETE CASCADE);
CREATE TABLE system_settings ("key" VARCHAR(64) NOT NULL, value TEXT NOT NULL, PRIMARY KEY ("key"));
INSERT INTO scheduled_jobs (id, name, jellyfin_item_id, item_type, scheduled_time, status, apscheduler_job_id,
    created_at, schedule_type, days_of_week, time_of_day)
VALUES ('j1', 'Friday movie', '1234', 'Movie', '2026-01-02 20:30:00.000000', 'failed', 'playback_j1',
        '2025-12-28 10:00:00.000000', 'weekly', 'fri', '20:30'),
       ('j2', 'Old movie', 'abc', 'Movie', '2025-12-01 20:30:00.000000', 'completed', 'playback_j2',
        '2025-11-30 10:00:00.000000', 'once', NULL, NULL);
INSERT INTO playlists VALUES ('p1', 'Kids', NULL, '2025-12-28 10:00:00.000000');
INSERT INTO playlist_items VALUES
    ('i1', 'p1', '55', 'Episode 1', 'Episode', NULL, 22, 0, '2025-12-28 10:00:00.000000'),
    ('x1', 'deleted-playlist', '56', 'Orphan', 'Episode', NULL, 22, 0, '2025-12-28 10:00:00.000000'),
    ('x2', 'deleted-playlist', '57', 'Orphan', 'Episode', NULL, 22, 1, '2025-12-28 10:00:00.000000');
INSERT INTO system_settings VALUES ('media_provider', 'plex'), ('tv_ip', '10.0.0.5');
"""


@pytest.fixture
def old_db(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_SCHEMA)
    conn.close()
    return path


def open_engine(path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{Path(path).as_posix()}")
    database.enable_sqlite_pragmas(engine, foreign_keys=True)
    return engine


def dump(path):
    conn = sqlite3.connect(path)
    schema = conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name").fetchall()
    rows = {
        table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
        for table in ("scheduled_jobs", "playlists", "playlist_items", "system_settings")
    }
    conn.close()
    return schema, rows


async def test_migration_keeps_every_row_and_works_afterwards(old_db):
    _, before = dump(old_db)
    engine = open_engine(old_db)
    assert await database.init_db(engine)
    _, after = dump(old_db)
    for table, rows in before.items():
        assert [row[:len(old)] for row, old in zip(after[table], rows)] == rows
        assert len(after[table]) == len(rows)

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        job = await session.get(ScheduledJob, "j1")
        assert (job.enabled, job.skip_next, job.attempts, job.media_provider, job.last_run_status) == (
            True, False, 0, None, None,
        )
        job.warning = "still writable"
        session.add(ScheduledJob(
            name="New", jellyfin_item_id="1", item_type="Movie", scheduled_time=job.scheduled_time, status="pending",
        ))
        playlist = (await session.execute(select(Playlist))).scalar_one()
        session.add(PlaylistItem(playlist_id=playlist.id, jellyfin_item_id="58", name="Episode 2", order=1))
        await session.commit()
        await session.refresh(playlist, ["items"])
        await session.delete(playlist)
        await session.commit()
        left = (await session.execute(select(PlaylistItem.id).order_by(PlaylistItem.id))).scalars().all()
        assert left == ["x1", "x2"]  # Orphans from before are left alone, and do no harm
    await engine.dispose()


async def test_migration_is_idempotent(old_db):
    engine = open_engine(old_db)
    assert await database.init_db(engine)
    first = dump(old_db)
    assert await database.init_db(engine)
    assert dump(old_db) == first
    await engine.dispose()


async def test_migration_continues_after_an_interruption(old_db, tmp_path):
    engine = open_engine(old_db)
    assert await database.init_db(engine)
    complete = {row[0] for row in dump(old_db)[0]}
    await engine.dispose()

    partial = tmp_path / "partial.db"
    with sqlite3.connect(partial) as conn:
        conn.executescript(OLD_SCHEMA)
        conn.execute("ALTER TABLE scheduled_jobs ADD COLUMN enabled BOOLEAN DEFAULT 1 NOT NULL")
        conn.execute("ALTER TABLE scheduled_jobs ADD COLUMN warning TEXT")
    conn.close()
    engine = open_engine(partial)
    assert await database.init_db(engine)
    assert {row[0] for row in dump(partial)[0]} == complete
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT COUNT(*) FROM scheduled_jobs WHERE enabled = 1"))).scalar() == 2
        await conn.execute(select(ScheduledJob))
    await engine.dispose()


async def test_failed_migration_is_loud_and_reported(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(database, "migration_error", None)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"this is not a database file, not even close" * 50)
    engine = create_async_engine(f"sqlite+aiosqlite:///{broken.as_posix()}")
    assert not await database.init_db(engine)
    assert "DATABASE MIGRATION FAILED" in caplog.text
    response = main.Response()
    health = await main.health(response)
    assert (response.status_code, health.status, health.database_ok) == (503, "degraded", False)
    assert "could not be updated" in health.detail
    await engine.dispose()


async def test_pragmas_on_both_databases(world):
    async with database.engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() == 5000
        assert (await conn.execute(text("PRAGMA foreign_keys"))).scalar() == 1
    _, engine = sched._create_scheduler()
    async with engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() == 5000
    await engine.dispose()


# --- Settings ---
async def test_blank_values_clear_a_setting_for_good(world, monkeypatch):
    monkeypatch.setattr(config.get_settings(), "plex_url", "http://from-env")
    async with database.AsyncSessionLocal() as session:
        assert (await get_active_settings(session))["plex_url"] == "http://from-env"
        saved = await save_active_settings(session, {"plex_url": "", "tv_ip": None, "adb_port": 5556})
        assert (saved["plex_url"], saved["adb_port"], saved["tv_ip"]) == ("", 5556, "")
        assert (await get_active_settings(session))["plex_url"] == ""


async def test_unusable_stored_values_fall_back(world):
    async with database.AsyncSessionLocal() as session:
        cfg = await save_active_settings(
            session, {"media_provider": "", "tv_type": "", "app_timezone": "", "adb_port": "abc"}
        )
    assert (cfg["media_provider"], cfg["tv_type"], cfg["app_timezone"], cfg["adb_port"]) == (
        "jellyfin", "android", "Asia/Jerusalem", 5555,
    )
    assert config.get_timezone({"app_timezone": "Mars/Base"}).key == "Asia/Jerusalem"


async def test_config_json_is_replaced_atomically(world, monkeypatch):
    async with database.AsyncSessionLocal() as session:
        await save_active_settings(session, {"tv_ip": "10.0.0.5"})
        path = Path(config.CONFIG_JSON_PATH)
        assert json.loads(path.read_text())["tv_ip"] == "10.0.0.5"

        def no_replace(*_):
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", no_replace)
        cfg = await save_active_settings(session, {"tv_ip": "10.0.0.6"})
    assert cfg["tv_ip"] == "10.0.0.6"  # The database has it
    assert json.loads(path.read_text())["tv_ip"] == "10.0.0.5"
    assert not list(path.parent.glob(".config-*"))


async def test_failed_save_raises(world, monkeypatch):
    async with database.AsyncSessionLocal() as session:
        async def fail():
            raise RuntimeError("disk full")

        monkeypatch.setattr(session, "commit", fail)
        with pytest.raises(RuntimeError):
            await save_active_settings(session, {"tv_ip": "10.0.0.9"})
    async with database.AsyncSessionLocal() as session:
        assert (await get_active_settings(session))["tv_ip"] == ""


def test_data_dir_override_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_SCHEDULER_DATA_DIR", str(tmp_path / "data"))
    assert config.get_data_dir() == str(tmp_path / "data")
    assert (tmp_path / "data").is_dir()
