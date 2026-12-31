"""Fakes and fixtures shared by the test_core_* files."""
import asyncio
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest_asyncio
from sqlalchemy import select

from app import database, main
from app import scheduler as sched
from app.config import CONFIG_JSON_PATH
from app.media_provider import PlaybackState, ProviderError
from app.models import JobRun, Playlist, PlaylistItem, ScheduledJob
from app.tv_controller import TVPrepResult

TZ = ZoneInfo("Asia/Jerusalem")
MINUTE = 60
HOUR = 3600
_real_sleep = asyncio.sleep


class FakeClock:
    """Starts at the real time; sleeping only moves it forward."""

    def __init__(self):
        self.mono = 1000.0
        self.wall = time.time()
        self.events = []  # (monotonic time, callback)

    def monotonic(self):
        return self.mono

    def time(self):
        return self.wall

    def after(self, seconds, callback):
        self.events.append((self.mono + seconds, callback))

    async def sleep(self, seconds):
        self.mono += seconds
        self.wall += seconds
        due = [event for event in self.events if event[0] <= self.mono]
        for event in due:
            self.events.remove(event)
            event[1]()
        await _real_sleep(0)


class FakeProvider:
    """A media server and the player on the TV, which plays its queue as the clock advances."""

    name = "Plex"

    def __init__(self, clock):
        self.clock = clock
        self.library = {"m1": 2 * HOUR}
        self.calls = []
        self.unreachable = 0  # Library lookups that fail before one works
        self.session = {"id": "tv", "device_name": "Test TV", "is_active": False}
        self.accepts = True  # False, or an exception to raise
        self.starts = True  # Whether an accepted command really starts playback
        self.stops = True
        self.override = None  # PlaybackState reported instead of the simulated one
        self.queue = []
        self.position = 0.0
        self.since = None  # Clock time playback last (re)started, None while not advancing
        self.state = "idle"
        self.plays_next = None  # (item id, runtime) the player continues with on its own
        self.media = [{"id": f"m{i}", "name": f"Movie {i}", "type": "Movie"} for i in range(5)]
        self.candidates = []

    # --- Player simulation ---
    def _advance(self):
        while self.state == "playing" and self.queue:
            position = self.position + self.clock.mono - self.since
            runtime = self.queue[0][1]
            if position < runtime:
                return position
            self.queue.pop(0)
            self.position, self.since = 0.0, self.since + runtime - self.position
            if not self.queue and self.plays_next:
                self.queue, self.plays_next = [self.plays_next], None
        if not self.queue:
            self.state = "idle"
        return self.position

    def pause(self):
        self.position = self._advance()
        self.state = "paused"

    def resume(self):
        self.state, self.since = "playing", self.clock.mono

    def quit(self):
        self.state, self.queue = "idle", []

    def switch_to(self, item_id, runtime):
        self.queue, self.position = [(item_id, runtime)], 0.0
        self.resume()

    async def get_playback_state(self, session_id):
        if self.override:
            return self.override
        position = self._advance()
        if self.state == "idle":
            return PlaybackState("idle")
        item_id, runtime = self.queue[0]
        return PlaybackState(self.state, item_id, f"Title {item_id}", int(position), runtime, session_id)

    # --- Provider interface ---
    async def get_items_runtime(self, item_ids):
        self.calls.append("lookup")
        if self.unreachable:
            self.unreachable -= 1
            raise ProviderError("Could not connect to Plex")
        return {i: self.library[i] for i in item_ids if i in self.library}

    async def wait_for_tv_session(self, timeout=45.0, interval=2.5):
        self.calls.append(f"wait {timeout}")
        return self.session

    async def find_tv_session(self):
        if isinstance(self.session, Exception):
            raise self.session
        return self.session

    async def play_on_session(self, session_id, item_ids, **tracks):
        self.calls.append(f"play {','.join(item_ids)}")
        self.tracks = tracks
        if isinstance(self.accepts, Exception):
            raise self.accepts
        if self.accepts and self.starts:
            self.queue, self.position = [(i, self.library[i] or HOUR) for i in item_ids], 0.0
            self.resume()
        return self.accepts

    async def stop_session(self, session_id):
        self.calls.append("stop")
        if self.stops:
            self.quit()
        return self.stops

    async def search_media(self, query=None, media_type="", category=None, genres=None, limit=5000):
        self.calls.append(f"search {query}")
        if isinstance(self.media, Exception):
            raise self.media
        return self.media

    async def get_seasons(self, series_id):
        raise ProviderError("Plex did not answer in time")

    async def get_episodes(self, series_id, season_id):
        return [{"id": "e1", "name": "Pilot"}]

    async def test_connection(self):
        return {"connected": True, "server_name": "Home", "version": "1", "users": [{"id": "u", "name": "Me"}]}

    async def list_tv_candidates(self):
        self.calls.append("candidates")
        return self.candidates

    def get_image_url(self, item_id, image_tag=None, max_width=300):
        return f"http://media/{item_id}"

    def get_image_headers(self):
        return {"X-Token": "secret"}


class FakeTV:
    def __init__(self):
        self.calls = []
        self.awake = False
        self.preps = []  # TVPrepResults to hand out before the default success
        self.sleeps = []  # Results of the next turn_off_tv() calls
        self.other_app = False
        self.last_error = ""
        self.token = None
        self.status = {"state": "device", "is_ready": True, "message": "Ready"}
        self.wakes = True
        self.block = None  # An asyncio.Event prepare() waits for

    async def prepare(self, on_step=None):
        self.calls.append("prepare")
        for stage in ("connecting", "waking", "launching"):
            await on_step(stage)
        if self.block:
            await self.block.wait()
        if self.preps:
            return self.preps.pop(0)
        was_awake, self.awake = self.awake, True
        return TVPrepResult(ok=True, state="device", was_awake=was_awake, app_launched=True)

    async def turn_off_tv(self):
        self.calls.append("sleep")
        result = self.sleeps.pop(0) if self.sleeps else True
        self.last_error = "" if result else "No answer"
        self.awake = self.awake and not result
        return result

    async def other_app_in_use(self):
        return self.other_app

    async def stop_media(self):
        self.calls.append("stop_media")
        return True

    async def wake(self):
        self.calls.append("wake")
        self.last_error = "" if self.wakes else "The screen did not turn on"
        return self.wakes

    async def launch_app(self, app=None):
        return True

    async def is_screen_on(self):
        return self.awake

    async def get_detailed_status(self, **kwargs):
        self.calls.append("status")
        return self.status

    async def connect(self, ip, port):
        return {"configured_ip": ip, "configured_port": port, **self.status}


class World:
    """A fresh app with a fake TV, media server and clock."""

    def __init__(self):
        self.clock = FakeClock()
        self.provider = FakeProvider(self.clock)
        self.tv = FakeTV()
        self.configs = []  # Settings the fakes were created with

    def get_media_provider(self, cfg):
        self.configs.append(dict(cfg))
        return self.provider

    def get_tv_controller(self, cfg):
        return self.tv

    async def add_job(self, **fields):
        defaults = dict(
            name="Movie night", jellyfin_item_id="m1", item_type="Movie", status="pending",
            scheduled_time=self.local(HOUR),
        )
        job = ScheduledJob(**{**defaults, **fields})
        async with database.AsyncSessionLocal() as session:
            session.add(job)
            await session.commit()
        return job

    async def add_playlist(self, *item_ids, name="List"):
        async with database.AsyncSessionLocal() as session:
            playlist = Playlist(name=name)
            playlist.items = [
                PlaylistItem(jellyfin_item_id=i, name=i, order=n, runtime_minutes=60) for n, i in enumerate(item_ids)
            ]
            session.add(playlist)
            await session.commit()
        return playlist

    async def job(self, job_id):
        async with database.AsyncSessionLocal() as session:
            return await session.get(ScheduledJob, job_id)

    async def runs(self, **filters):
        async with database.AsyncSessionLocal() as session:
            query = select(JobRun).filter_by(**filters).order_by(JobRun.started_ts, JobRun.finished_ts)
            return (await session.execute(query)).scalars().all()

    async def play(self, job, trigger="schedule"):
        """Run a job to its end and return (job, run) as recorded."""
        await sched.start_run(job.id, trigger)
        await self.finish()
        return await self.job(job.id), (await self.runs(job_id=job.id))[-1]

    async def finish(self):
        if sched.active_run():
            await asyncio.wait_for(asyncio.shield(sched.active_run().task), 20)

    def local(self, offset=0):
        """Naive wall-clock time, some seconds from now."""
        return datetime.fromtimestamp(time.time() + offset, TZ).replace(tzinfo=None, microsecond=0)


async def until(condition, timeout=10):
    """Wait in real time for something to become true."""
    deadline = time.monotonic() + timeout
    while True:
        result = condition()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return result
        assert time.monotonic() < deadline, "timed out"
        await _real_sleep(0.02)


async def running(world, **fields):
    """A job that has reached playback and stays there until released."""
    world.gate = asyncio.Event()
    real_sleep = world.clock.sleep

    async def sleep(seconds):
        if seconds == sched.POLL_INTERVAL:
            await world.gate.wait()
        await real_sleep(seconds)

    world.clock.sleep = sleep
    job = await world.add_job(**{"scheduled_time": world.local(-1), **fields})
    await sched.start_run(job.id, "manual")
    await until(lambda: sched.active_run() and sched.active_run().stage == "playing")
    return job


@pytest_asyncio.fixture
async def world(monkeypatch):
    fresh = World()
    monkeypatch.setattr(sched, "clock", fresh.clock)
    monkeypatch.setattr(sched, "_run_lock", asyncio.Lock())
    for module in (sched, main):
        monkeypatch.setattr(module, "get_media_provider", fresh.get_media_provider)
        monkeypatch.setattr(module, "get_tv_controller", fresh.get_tv_controller)
    for shared in (main._tv_status, main._tv_suggestion, main._search_results):
        shared.clear()
    monkeypatch.setattr(sched, "TIMER_DB", f"timers-{uuid.uuid4().hex}.db")
    Path(CONFIG_JSON_PATH).unlink(missing_ok=True)
    async with database.engine.begin() as conn:
        await conn.run_sync(database.Base.metadata.drop_all)
    assert await database.init_db()
    yield fresh
    await sched.stop_scheduler()
    await database.engine.dispose()


@pytest_asyncio.fixture
async def client(world):
    """HTTP client for the app, with real timers running."""
    await sched.start_scheduler()
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def in_future(hours=1):
    return (datetime.now(TZ) + timedelta(hours=hours)).replace(tzinfo=None, microsecond=0).isoformat()
