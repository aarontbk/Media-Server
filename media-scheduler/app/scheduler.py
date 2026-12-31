"""
Timers and playback runs.

Every playback, whether started by a timer or a button, takes the same path:
start_run() -> PlaybackRun (wake, play, confirm) -> PlaybackMonitor (decide when it is
over) -> sleep the TV -> history. The app database is the source of truth; APScheduler
only holds timers, which are rebuilt from it at every start.
"""
import asyncio
import functools
import json
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as wall_time
from zoneinfo import ZoneInfo

from apscheduler import (
    AsyncScheduler, ConflictPolicy, JobOutcome, JobReleased, JobResult, RunState, current_job,
)
from apscheduler.abc import Trigger
from apscheduler.datastores.sqlalchemy import SQLAlchemyDataStore
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.config import get_active_settings, get_data_dir, get_db_url, get_timezone, save_active_settings
from app.database import AsyncSessionLocal, enable_sqlite_pragmas
from app.media_provider import BaseMediaProvider, PlaybackState, ProviderError
from app.models import JobRun, Playlist, PlaylistItem, ScheduledJob
from app.provider_factory import get_media_provider, get_tv_controller
from app.schemas import WEEKDAYS, normalise_days, normalise_time_of_day
from app.tv_controller import BaseTVController, TVPrepResult

logger = logging.getLogger(__name__)

MISFIRE_GRACE = 300  # A timer this many seconds late still plays; later than that it is "missed"
RETRY_WAITS = (5, 15)  # Pauses between the attempts to start playback
SESSION_TIMEOUT = 45
SESSION_TIMEOUT_TV_UNREACHABLE = 10
CONFIRM_TIMEOUT = 45
CONFIRM_INTERVAL = 2.5
POLL_INTERVAL = 10
SAVE_INTERVAL = 60
SUPERVISE_INTERVAL = 30
HISTORY_LIMIT = 300

TIMER_PREFIX = "playback_"
TIMER_DB = "apscheduler.db"
WATCHING_STAGES = ("playing", "paused", "finishing")
STAGE_MESSAGES = {
    "queued": "Getting ready",
    "connecting": "Connecting to the TV",
    "waking": "Waking the TV",
    "launching": "Opening the media app",
    "waiting_player": "Waiting for the player on the TV",
    "starting": "Starting playback",
    "confirming": "Checking that playback started",
    "playing": "Playing",
    "paused": "Paused",
    "finishing": "Finishing up",
}
# What a one-time job becomes after a run. Recurring jobs always go back to "pending", and so
# does a one-time job that was run by hand before its time.
ONE_TIME_STATUS = {"completed": "completed", "failed": "failed", "missed": "missed", "stopped": "cancelled"}


class Clock:
    """Time source for runs. Tests replace it so hours of playback take milliseconds."""

    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


clock = Clock()


class RunError(Exception):
    """An attempt to start playback failed. The message is shown to the user."""


class UnplayableError(RunError):
    """Playback cannot start and trying again would not help."""


class JobNotFoundError(Exception):
    """The job was deleted in the meantime."""


class JobRunningError(Exception):
    """The job is already playing."""


class SchedulerUnavailableError(Exception):
    """No timer can be set right now."""


# --- Wall-clock time ---
# Job times are stored as naive wall-clock time in the configured zone. Arithmetic is done
# on epoch seconds, because adding hours to wall-clock time is wrong across clock changes.

def to_timestamp(local: datetime, tz: ZoneInfo) -> int:
    """Epoch seconds of a naive local time. A repeated hour means its first occurrence."""
    return int(local.replace(tzinfo=tz, fold=0).timestamp())


def to_local(timestamp: float, tz: ZoneInfo) -> datetime:
    """Naive local wall-clock time of an epoch timestamp."""
    return datetime.fromtimestamp(timestamp, tz).replace(tzinfo=None, fold=0)


def next_occurrence(time_of_day: str, days_of_week: str | None, tz: ZoneInfo, after: float) -> datetime:
    """First time after an epoch timestamp that a recurring rule matches (None = every day)."""
    hour, minute = map(int, normalise_time_of_day(time_of_day).split(":"))
    days = normalise_days(days_of_week).split(",") if days_of_week else WEEKDAYS
    today = datetime.fromtimestamp(after, tz).date()
    for offset in range(9):
        day = today + timedelta(days=offset)
        if WEEKDAYS[day.weekday()] in days:
            timestamp = to_timestamp(datetime.combine(day, wall_time(hour, minute)), tz)
            if timestamp > after:
                return datetime.fromtimestamp(timestamp, tz)
    raise ValueError("no day of the week is selected")


def _recurrence(job: ScheduledJob) -> tuple[str, str | None]:
    """(time_of_day, days_of_week), with the defaults older versions applied to blank fields."""
    days = None if job.schedule_type == "daily" else (job.days_of_week or "fri")
    return job.time_of_day or "20:00", days


def next_run(job: ScheduledJob, tz: ZoneInfo) -> datetime | None:
    """When the job will next really play, or None if it will not."""
    if not job.enabled:
        return None
    if not job.is_recurring:
        if job.status != "pending":
            return None
        return datetime.fromtimestamp(to_timestamp(job.scheduled_time, tz), tz)
    try:
        upcoming = next_occurrence(*_recurrence(job), tz, clock.time())
        if job.skip_next:
            upcoming = next_occurrence(*_recurrence(job), tz, upcoming.timestamp())
        return upcoming
    except ValueError:
        return None


class RecurringTrigger(Trigger):
    """
    Fires at a wall-clock time on the given weekdays.

    Used instead of APScheduler's CronTrigger, which returns the same instant forever
    (hanging the scheduler) once it fires inside the hour that a clock change repeats.
    """

    def __init__(self, time_of_day: str, days_of_week: str | None, tz: ZoneInfo, after: float):
        self.time_of_day = time_of_day
        self.days_of_week = days_of_week
        self.timezone = tz.key
        self.after = after

    def next(self) -> datetime:
        fire_time = next_occurrence(self.time_of_day, self.days_of_week, ZoneInfo(self.timezone), self.after)
        self.after = fire_time.timestamp()
        return fire_time

    def __getstate__(self) -> dict:
        return dict(self.__dict__)

    def __setstate__(self, state: dict) -> None:
        self.__dict__.update(state)

    def __repr__(self) -> str:
        return f"RecurringTrigger({self.days_of_week or 'daily'} {self.time_of_day} {self.timezone})"


# --- Deciding when playback is over ---
@dataclass(slots=True)
class QueueItem:
    id: str
    runtime: int | None = None  # Seconds, None if the library does not know


@dataclass(slots=True)
class Verdict:
    """How a run ends."""

    status: str  # "completed" | "stopped"
    message: str | None = None
    sleep_tv: bool = True
    stop_player: bool = False


def _same_item(a: str, b: str) -> bool:
    return a.replace("-", "").lower() == b.replace("-", "").lower()


class PlaybackMonitor:
    """
    Decides from successive player states when a queue is over and what to do with the TV.

    Pure and synchronous: it is fed a PlaybackState and a monotonic time, and returns a
    Verdict once the run should end. Between reports it extrapolates the position, so it
    can still tell a finished movie from a stopped one after losing contact for a while.
    """

    FINISHED_AT = 0.9  # Share of an item that counts as watched to the end (credits)
    IDLE_AFTER_END = 30
    IDLE_BETWEEN_ITEMS = 120
    IDLE_EARLY = 300
    PARKED_AT_END = 60
    OVERRUN = 150
    ASSUMED_RUNTIME = 3 * 3600  # Deliberately long: better a late sleep than a cut-off movie
    MAX_STEP = 30  # Most time one report can add to a timer, e.g. after losing contact

    def __init__(self, items: list[QueueItem], pause_limit: float, now: float):
        self.items = items
        self.pause_limit = pause_limit
        self.index = 0
        self.duration = items[0].runtime
        self._position = 0.0  # Within the current item, as of _anchor
        self._anchor = now
        self._advancing = True
        self._reported: int | None = None
        self._last_state: str | None = None  # Last state other than "unknown"
        self._last_seen = now
        self._idle = self._paused = self._parked = 0.0

    def observe(self, state: PlaybackState, now: float) -> Verdict | None:
        if state.state == "unknown":
            if now >= self._deadline():
                return Verdict("completed", "Lost contact with the player; ended at the expected time")
            return None

        step = min(now - self._last_seen, self.MAX_STEP)
        previous = self._last_state
        self._last_state = state.state
        self._last_seen = now
        if state.state == "idle":
            return self._on_idle(previous, step, now)

        index = self._locate(state, now)
        if index is None:
            self._last_state = "foreign"
            return self._on_foreign_item(previous, now)
        moved_on = index != self.index
        if moved_on:
            self.index = index
            self.duration = self.items[index].runtime
            self._position, self._anchor = 0.0, now
            self._reported = None
        self.duration = state.duration_seconds or self.duration
        if state.state == "paused":
            return self._on_paused(state, moved_on or previous != "paused", step, now)
        return self._on_playing(state, previous, step, now)

    def expected_end(self) -> float:
        """Monotonic time at which the whole queue should be over."""
        start = self._anchor if self._advancing else self._last_seen
        remaining = max(0, (self.duration or self.ASSUMED_RUNTIME) - self._position)
        return start + remaining + sum(item.runtime or self.ASSUMED_RUNTIME for item in self.items[self.index + 1:])

    @property
    def end_is_known(self) -> bool:
        return bool(self.duration) and all(item.runtime for item in self.items[self.index + 1:])

    def is_long_over(self, now: float) -> bool:
        """True if it should have ended over an hour ago, so the TV may have a new use since."""
        return now > self._deadline() + 3600

    def snapshot(self, now: float, wall: float) -> dict:
        return {
            "index": self.index,
            "duration": self.duration,
            "position": self._position_at(now),
            "playing": self._advancing,
            "at": wall,
        }

    def restore(self, snapshot: dict, now: float, wall: float) -> None:
        """Continue from a snapshot, allowing for the time that has passed since."""
        self.index = snapshot["index"]
        self.duration = snapshot["duration"]
        self._position = snapshot["position"]
        self._advancing = snapshot["playing"]
        self._anchor = self._last_seen = now - max(0, wall - snapshot["at"])
        self._last_state = "playing" if self._advancing else "paused"

    # --- One handler per kind of report ---
    def _on_playing(self, state: PlaybackState, previous: str | None, step: float, now: float) -> Verdict | None:
        self._idle = self._paused = 0.0
        moving = state.position_seconds is not None and state.position_seconds != self._reported
        if moving or not self._advancing:
            position = self._position if state.position_seconds is None else state.position_seconds
            self._position, self._anchor, self._advancing = position, now, True
            self._parked = 0.0
        elif previous in ("playing", "buffering"):
            self._parked += step
        self._reported = state.position_seconds

        if self._on_last_item and state.at_end and self._parked >= self.PARKED_AT_END:
            return Verdict("completed")
        if now >= self._deadline():
            return Verdict("completed", "The player stopped reporting progress; ended at the expected time")
        return None

    def _on_paused(self, state: PlaybackState, just_paused: bool, step: float, now: float) -> Verdict | None:
        self._idle = self._parked = 0.0
        position = state.position_seconds
        touched = None not in (position, self._reported) and abs(position - self._reported) > 2
        self._paused = 0.0 if just_paused or touched else self._paused + step
        self._position = self._position_at(now) if position is None else position
        self._reported = position
        self._advancing = False

        if self._on_last_item and state.at_end and self._paused >= self.PARKED_AT_END:
            return Verdict("completed")
        if self._paused >= self.pause_limit:
            return Verdict("stopped", f"Paused for {int(self.pause_limit // 60)} minutes")
        return None

    def _on_idle(self, previous: str | None, step: float, now: float) -> Verdict | None:
        if previous == "idle":
            self._idle += step
        else:
            self._idle = self._paused = self._parked = 0.0
            self._position = self._position_at(now)
            self._advancing = False
            self._skip_items_played_unseen()

        if not self._has_finished_item(now):
            if self._idle >= self.IDLE_EARLY:
                return Verdict("stopped", "Playback was stopped before the end")
        elif not self._on_last_item:
            if self._idle >= self.IDLE_BETWEEN_ITEMS:
                return Verdict(
                    "stopped", f"Playback did not continue after item {self.index + 1} of {len(self.items)}"
                )
        elif self._idle >= self.IDLE_AFTER_END:
            return Verdict("completed")
        return None

    def _on_foreign_item(self, previous: str | None, now: float) -> Verdict | None:
        overshoot = self._position_at(now) - (self.duration or 0)
        if self._on_last_item and self._has_finished_item(now) and overshoot <= self.IDLE_BETWEEN_ITEMS:
            return Verdict("completed", stop_player=True)
        # Leaving the TV on for good deserves more than a single, possibly stale, report
        if previous == "foreign":
            return Verdict("stopped", "Something else was started on the TV", sleep_tv=False)
        return None

    # --- Position arithmetic ---
    @property
    def _on_last_item(self) -> bool:
        return self.index == len(self.items) - 1

    def _position_at(self, now: float) -> float:
        return self._position + (now - self._anchor if self._advancing else 0)

    def _has_finished_item(self, now: float) -> bool:
        return bool(self.duration) and self._position_at(now) >= self.duration * self.FINISHED_AT

    def _locate(self, state: PlaybackState, now: float) -> int | None:
        """Queue index of the item a player reports, or None if it is not in the queue."""
        if state.item_id is None:
            return self.index
        matches = [i for i, item in enumerate(self.items) if _same_item(item.id, state.item_id)]
        if not matches:
            return None
        # The same item can be queued twice in a row; it moved on if it started over
        restarted = self._has_finished_item(now) and (state.position_seconds or 0) < self._position / 2
        if self.index in matches and not (restarted and self.index + 1 in matches):
            return self.index
        return next((i for i in matches if i > self.index), matches[0])

    def _skip_items_played_unseen(self) -> None:
        while (
            self.duration
            and not self._on_last_item
            and self._position > self.duration + self.IDLE_BETWEEN_ITEMS
        ):
            self._position -= self.duration
            self.index += 1
            self.duration = self.items[self.index].runtime

    def _deadline(self) -> float:
        """When to stop believing that playback is still going on without evidence."""
        allowance = self.pause_limit - self._paused if self._last_state == "paused" else 0
        return self.expected_end() + self.OVERRUN + allowance


# --- Runs ---
_uninterruptible: set[asyncio.Task] = set()


def uninterrupted(function):
    """
    Let database work finish before a cancellation takes effect. aiosqlite does not roll back
    when it is cancelled halfway, which leaves the database locked for everyone else.
    """
    @functools.wraps(function)
    async def wrapper(*args, **kwargs):
        task = asyncio.create_task(function(*args, **kwargs))
        _uninterruptible.add(task)
        task.add_done_callback(_uninterruptible.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.wait({task}, timeout=20)
            raise

    return wrapper


async def _bounded(awaitable: Awaitable, seconds: float, what: str):
    """Last line of defence against a call that never returns."""
    try:
        return await asyncio.wait_for(awaitable, seconds)
    except asyncio.TimeoutError:
        raise RunError(f"{what} took too long") from None


def _describe(error: Exception) -> str:
    return str(error) or type(error).__name__


@uninterrupted
async def _read_settings() -> dict:
    async with AsyncSessionLocal() as session:
        return await get_active_settings(session)


@uninterrupted
async def _read_item_ids(job: ScheduledJob) -> list[str]:
    async with AsyncSessionLocal() as session:
        return await get_item_ids(session, job)


async def get_item_ids(session: AsyncSession, job: ScheduledJob) -> list[str]:
    """Library IDs a job plays, in order. Raises UnplayableError if there are none."""
    if job.target_type != "playlist":
        return json.loads(job.item_ids) if job.item_ids else [job.jellyfin_item_id]
    if await session.get(Playlist, job.jellyfin_item_id) is None:
        raise UnplayableError("The playlist no longer exists")
    ids = (await session.execute(
        select(PlaylistItem.jellyfin_item_id)
        .where(PlaylistItem.playlist_id == job.jellyfin_item_id)
        .order_by(PlaylistItem.order.asc())
    )).scalars().all()
    if not ids:
        raise UnplayableError("The playlist is empty")
    return list(ids)


async def find_items(provider: BaseMediaProvider, item_ids: list[str]) -> tuple[list[QueueItem], str | None]:
    """Look items up in the library. Returns those that exist, and a warning about the rest."""
    runtimes = await _bounded(provider.get_items_runtime(item_ids), 60, f"The {provider.name} library lookup")
    items = [QueueItem(item_id, runtimes[item_id] or None) for item_id in item_ids if item_id in runtimes]
    missing = len(item_ids) - len(items)
    if not items:
        what = "This item is" if missing == 1 else f"All {missing} items are"
        raise UnplayableError(f"{what} no longer in the {provider.name} library")
    if missing:
        return items, f"{missing} of {len(item_ids)} items are no longer in the library and were skipped"
    return items, None


class PlaybackRun:
    """One managed playback: start it, watch it, and put the TV to sleep afterwards."""

    def __init__(self, job: ScheduledJob, record: JobRun):
        self.id = record.id
        self.job = job
        self.job_id = job.id
        self.media_provider = record.media_provider
        self.auto_turn_off = job.auto_turn_off
        self.cfg: dict = {}
        self.provider: BaseMediaProvider | None = None
        self.tv: BaseTVController | None = None

        # Live progress, shown in the job list
        self.stage = "queued"
        self.stage_message = STAGE_MESSAGES["queued"]
        self.attempts = 0
        self.warning: str | None = None
        self.now_playing: str | None = None
        self.position_seconds: int | None = None
        self.duration_seconds: int | None = None
        self.turn_off_ts: int | None = None

        self.items: list[QueueItem] = []
        self.session_id: str | None = None
        self.play_sent = False
        self.was_awake: bool | None = None  # Before we, or a run this one replaced, woke the TV
        self.monitor: PlaybackMonitor | None = None  # Set once playback is confirmed
        self.outcome: str | None = None
        self.task: asyncio.Task | None = None
        self._saved_at = 0.0

    # --- Lifecycle ---
    async def execute(self) -> None:
        try:
            if self.monitor is None:
                await self._start_playback()
                self.monitor = PlaybackMonitor(self.items, self._pause_limit, clock.monotonic())
            else:
                await self._load_clients()
                self.monitor.pause_limit = self._pause_limit
                if self.monitor.is_long_over(clock.monotonic()):
                    self._warn("The app was not running when this ended, so the TV was not put to sleep")
                    await self.close("completed", None)
                    return
            await self._finish(await self._watch())
        except Exception as e:
            if not isinstance(e, (RunError, ProviderError)):
                logger.exception(f"Unexpected error while running job {self.job_id}")
            # Only undo our own wake-up, and never once something has been playing
            slept = False
            if self.monitor is None and self.auto_turn_off and self.was_awake is False:
                slept = await self.sleep_tv()
            await self.close("failed", _describe(e), slept)

    async def close(self, status: str, message: str | None, slept: bool = False) -> None:
        """Record the outcome and make room for the next run."""
        global _active
        self.outcome = status
        logger.info(f"Run of '{self.job.name}' {status}" + (f": {message}" if message else ""))
        try:
            for wait in (*RETRY_WAITS, None):
                try:
                    await _save_outcome(self, status, message, slept)
                    break
                except Exception as e:
                    logger.error(f"Could not record the outcome of job {self.job_id}: {e}")
                    if wait is not None:
                        await clock.sleep(wait)
        finally:
            if _active is self:
                _active = None

    async def _load_clients(self) -> None:
        """Read the settings afresh, so a corrected TV address applies to the next attempt."""
        cfg = await _read_settings()
        if self.media_provider:
            cfg["media_provider"] = self.media_provider
        self.cfg = cfg
        self.provider = get_media_provider(cfg)
        self.tv = get_tv_controller(cfg)

    @property
    def _pause_limit(self) -> float:
        return self.cfg["pause_limit_minutes"] * 60

    # --- Starting playback ---
    async def _start_playback(self) -> None:
        for wait in (*RETRY_WAITS, None):
            self.attempts += 1
            try:
                await self._attempt()
                return
            except UnplayableError:
                raise
            except Exception as e:
                expected = isinstance(e, (RunError, ProviderError))
                logger.warning(
                    f"Attempt {self.attempts} to play '{self.job.name}' failed at '{self.stage}': {e}",
                    exc_info=not expected,
                )
                if wait is None:
                    raise
                self.stage_message = f"{_describe(e).rstrip('.')}. Trying again"
                await self.save()
            await clock.sleep(wait)

    async def _attempt(self) -> None:
        await self._load_clients()
        if not self.items:
            await self._resolve_items()
        if self.play_sent and self._is_ours(await self._playback_state()):
            return  # The previous attempt worked after all, only slower than we waited

        prep = await self._prepare_tv()
        await self._set_stage("waiting_player", f"Waiting for {self.provider.name} on the TV")
        timeout = SESSION_TIMEOUT if prep.ok else SESSION_TIMEOUT_TV_UNREACHABLE
        player = await _bounded(
            self.provider.wait_for_tv_session(timeout=timeout), timeout + 30, "Waiting for the player"
        )
        if not player:
            if prep.ok:
                raise RunError(f"The TV is on, but {self.provider.name} did not become available on it")
            raise RunError(prep.message or "The TV could not be reached")

        self.session_id = player["id"]
        await self._set_stage("starting")
        accepted = await _bounded(
            self.provider.play_on_session(
                self.session_id,
                [item.id for item in self.items],
                audio_language=self.job.audio_language,
                subtitle_enabled=self.job.subtitle_enabled,
                subtitle_language=self.job.subtitle_language,
            ),
            90,
            "The play command",
        )
        if not accepted:
            raise RunError("The TV did not accept the play command")
        self.play_sent = True
        await self._set_stage("confirming")
        await self._confirm_playback()

    async def _resolve_items(self) -> None:
        self.items, warning = await find_items(self.provider, await _read_item_ids(self.job))
        if warning:
            self._warn(warning)

    async def _prepare_tv(self) -> TVPrepResult:
        try:
            prep = await _bounded(self.tv.prepare(self._set_stage), 180, "Preparing the TV")
        except Exception as e:
            logger.warning(f"Preparing the TV failed: {e}")
            prep = TVPrepResult(ok=False, message=_describe(e))
        if self.was_awake is None:
            self.was_awake = prep.was_awake
        await self._save_tv_token()
        return prep

    async def _confirm_playback(self) -> None:
        deadline = clock.monotonic() + CONFIRM_TIMEOUT
        player_answered = False
        while True:
            state = await self._playback_state()
            if self._is_ours(state):
                return
            player_answered = player_answered or state.state != "unknown"
            if clock.monotonic() >= deadline:
                break
            await clock.sleep(CONFIRM_INTERVAL)
        if player_answered:
            raise RunError("The TV accepted the play command, but playback did not start")
        self._warn("Playback could not be confirmed; going by the expected running time")

    def _is_ours(self, state: PlaybackState) -> bool:
        if state.state not in ("playing", "buffering", "paused"):
            return False
        return state.item_id is None or any(_same_item(item.id, state.item_id) for item in self.items)

    async def _playback_state(self) -> PlaybackState:
        try:
            return await _bounded(self.provider.get_playback_state(self.session_id), 30, "The player status")
        except Exception as e:
            logger.warning(f"Could not read the player state: {e}")
            return PlaybackState("unknown")

    # --- While it plays ---
    async def _watch(self) -> Verdict:
        while True:
            state = await self._playback_state()
            verdict = self.monitor.observe(state, clock.monotonic())
            await self._report(state)
            if verdict:
                return verdict
            await clock.sleep(POLL_INTERVAL)

    async def _report(self, state: PlaybackState) -> None:
        """Publish live progress, writing it to the database only when it matters."""
        before = (self.stage, self.now_playing)
        previous_end = self.turn_off_ts or 0
        if self.stage not in WATCHING_STAGES:
            self.stage = "playing"
        if self._is_ours(state):
            self.stage = "paused" if state.state == "paused" else "playing"
            self.stage_message = STAGE_MESSAGES[self.stage]
            self.now_playing = state.title or self.now_playing
            self.position_seconds = state.position_seconds
            self.duration_seconds = state.duration_seconds or self.monitor.duration
        elif state.state == "unknown":
            self.stage_message = "Waiting to hear from the player"
        elif state.state == "idle":
            self.stage_message = "Nothing is playing right now"

        self.turn_off_ts = None
        if self.auto_turn_off and self.monitor.end_is_known:
            remaining = max(0, self.monitor.expected_end() - clock.monotonic())
            self.turn_off_ts = int(clock.time() + remaining + PlaybackMonitor.IDLE_AFTER_END)
        if (
            before != (self.stage, self.now_playing)
            or abs((self.turn_off_ts or 0) - previous_end) > 30
            or clock.monotonic() - self._saved_at >= SAVE_INTERVAL
        ):
            await self.save()

    # --- Ending ---
    async def _finish(self, verdict: Verdict) -> None:
        await self._set_stage("finishing")
        slept = False
        if self.auto_turn_off:
            if verdict.stop_player:
                await self.stop_player()
            if verdict.sleep_tv:
                slept = await self.sleep_tv()
        await self.close(verdict.status, verdict.message, slept)

    async def stop_player(self) -> None:
        if self.session_id is None:
            return
        try:
            if await _bounded(self.provider.stop_session(self.session_id), 30, "Stopping the player"):
                return
            if await _bounded(self.tv.stop_media(), 30, "Stopping the player"):
                return
            reason = self.tv.last_error
        except Exception as e:
            reason = _describe(e)
        self._warn("The player could not be stopped" + (f": {reason}" if reason else ""))

    async def sleep_tv(self, requested: bool = False) -> bool:
        """
        Put the TV in standby. Unless the user asked for it just now, leave the TV alone if
        the viewer has moved on to another app, and try again if it does not work.
        """
        try:
            await self._load_clients()
        except Exception as e:
            logger.warning(f"Could not reload the settings, using the previous ones: {e}")
        reason = ""
        for wait in (None,) if requested else (*RETRY_WAITS, None):
            if not requested and await self._other_app_in_use():
                self._warn("The TV was left on because another app is in use")
                return False
            try:
                if await _bounded(self.tv.turn_off_tv(), 60, "Putting the TV to sleep"):
                    await self._save_tv_token()
                    return True
                reason = self.tv.last_error
            except Exception as e:
                reason = _describe(e)
            logger.warning(f"Could not put the TV to sleep: {reason}")
            if wait is not None:
                await clock.sleep(wait)
        self._warn("The TV could not be put to sleep" + (f": {reason}" if reason else ""))
        return False

    async def _other_app_in_use(self) -> bool:
        try:
            return await _bounded(self.tv.other_app_in_use(), 30, "Checking the TV") is True
        except Exception as e:
            logger.warning(f"Could not check which app is in use: {e}")
            return False

    # --- Bookkeeping ---
    def _warn(self, message: str) -> None:
        if message not in (self.warning or ""):
            self.warning = f"{self.warning.rstrip('.')}. {message}" if self.warning else message

    async def _set_stage(self, stage: str, message: str | None = None) -> None:
        self.stage = stage
        self.stage_message = message or STAGE_MESSAGES.get(stage, stage)
        await self.save()

    @uninterrupted
    async def save(self) -> None:
        """Store progress, so that a restarted app can resume. A failure never ends the run."""
        self._saved_at = clock.monotonic()
        resume_state = {
            "items": [[item.id, item.runtime] for item in self.items],
            "session_id": self.session_id,
            "play_sent": self.play_sent,
            "was_awake": self.was_awake,
            "monitor": self.monitor.snapshot(clock.monotonic(), clock.time()) if self.monitor else None,
        }
        try:
            async with AsyncSessionLocal() as session:
                tz = get_timezone(await get_active_settings(session))
                record = await session.get(JobRun, self.id)
                record.stage = self.stage
                record.attempts = self.attempts
                record.resume_state = json.dumps(resume_state)
                job = await session.get(ScheduledJob, self.job_id)
                if job:
                    job.attempts = self.attempts
                    job.warning = self.warning
                    if self.items and all(item.runtime for item in self.items):
                        job.runtime_minutes = sum(item.runtime for item in self.items) // 60
                    if self.monitor:
                        job.turn_off_at = to_local(self.turn_off_ts, tz) if self.turn_off_ts else None
                await session.commit()
        except Exception as e:
            logger.warning(f"Could not save the progress of job {self.job_id}: {e}")

    def resume_from(self, record: JobRun) -> None:
        """Take over a run that an earlier process left behind."""
        saved = json.loads(record.resume_state or "{}")
        self.items = [QueueItem(item_id, runtime) for item_id, runtime in saved.get("items", [])]
        self.session_id = saved.get("session_id")
        self.play_sent = saved.get("play_sent", False)
        self.was_awake = saved.get("was_awake")
        if record.stage in WATCHING_STAGES and saved.get("monitor"):
            self.stage = record.stage
            self.stage_message = STAGE_MESSAGES[record.stage]
            self.attempts = record.attempts
            self.monitor = PlaybackMonitor(self.items, 0, clock.monotonic())
            self.monitor.restore(saved["monitor"], clock.monotonic(), clock.time())

    @uninterrupted
    async def _save_tv_token(self) -> None:
        """Keep a pairing token the TV handed out, or it would ask for permission every time."""
        token = getattr(self.tv, "token", None)
        if not token or token == self.cfg.get("samsung_ws_token"):
            return
        try:
            async with AsyncSessionLocal() as session:
                await save_active_settings(session, {"samsung_ws_token": token})
            self.cfg["samsung_ws_token"] = token
        except Exception as e:
            logger.warning(f"Could not save the TV pairing token: {e}")


_active: PlaybackRun | None = None
_run_lock = asyncio.Lock()


def active_run(job_id: str | None = None) -> PlaybackRun | None:
    """The run in progress, if any (and if it belongs to the given job)."""
    return _active if _active and job_id in (None, _active.job_id) else None


def _launch(run: PlaybackRun) -> None:
    global _active
    _active = run
    run.task = asyncio.create_task(run.execute(), name=f"playback-{run.job_id}")


async def start_run(job_id: str, trigger: str, scheduled_ts: int | None = None) -> None:
    """Start playing a job now, replacing whatever run is active, and return at once."""
    async with _run_lock:
        if active_run(job_id):
            raise JobRunningError
        async with AsyncSessionLocal() as session:
            job = await session.get(ScheduledJob, job_id)
        if job is None:
            raise JobNotFoundError
        replaced = _active
        await _stop_active(f'Replaced by "{job.name}"')

        now = int(clock.time())
        async with AsyncSessionLocal() as session:
            cfg = await get_active_settings(session)
            tz = get_timezone(cfg)
            job = await session.get(ScheduledJob, job_id)
            if job is None:
                raise JobNotFoundError
            record = JobRun(
                job_id=job.id,
                job_name=job.name,
                trigger=trigger,
                status="running",
                stage="queued",
                media_provider=job.media_provider or cfg["media_provider"],
                scheduled_ts=scheduled_ts,
                started_ts=now,
            )
            session.add(record)
            await _prune_history(session)
            job.status = "running"
            job.started_at = to_local(now, tz)
            job.error_message = job.warning = None
            job.attempts = 0
            estimated = job.auto_turn_off and job.runtime_minutes
            job.turn_off_at = to_local(now + job.runtime_minutes * 60, tz) if estimated else None
            await session.commit()

        run = PlaybackRun(job, record)
        if replaced and replaced.was_awake is False:
            run.was_awake = False
        _launch(run)
    if not job.is_recurring:
        await disarm_job(job_id)


async def stop_run(job_id: str, message: str, stop_player: bool = False, sleep_tv: bool = False) -> bool:
    """End a job's run early. Returns False if it was not running."""
    async with _run_lock:
        if not active_run(job_id):
            return False
        await _stop_active(message, stop_player, sleep_tv)
        return True


async def _stop_active(message: str, stop_player: bool = False, sleep_tv: bool = False) -> None:
    run = _active
    if run is None:
        return
    if run.outcome is None:
        run.task.cancel()
    await asyncio.wait({run.task}, timeout=30)
    if run.outcome is None:
        if stop_player:
            await run.stop_player()
        slept = await run.sleep_tv(requested=True) if sleep_tv else False
        await run.close("stopped", message, slept)


@uninterrupted
async def _save_outcome(run: PlaybackRun, status: str, message: str | None, slept: bool) -> None:
    now = int(clock.time())
    async with AsyncSessionLocal() as session:
        record = await session.get(JobRun, run.id)
        record.status = status
        record.stage = run.stage
        record.attempts = run.attempts
        record.message = ". ".join(part.rstrip(".") for part in (message, run.warning) if part) or None
        record.finished_ts = now
        record.resume_state = None
        job = await session.get(ScheduledJob, run.job_id)
        if job:
            tz = get_timezone(await get_active_settings(session))
            job.attempts = run.attempts
            job.warning = run.warning
            job.turn_off_at = to_local(now, tz) if slept else None
            still_due = _is_still_due(job, record.trigger, tz)
            _apply_outcome(job, status, message, record.started_ts, still_due)
        await session.commit()
    if job and still_due:
        try:
            await arm_job(job, tz)
        except Exception as e:  # _arm_missing_timers() sets it within half a minute
            logger.warning(f"Could not set the timer of job {job.id} again yet: {e}")


def _is_still_due(job: ScheduledJob, trigger: str, tz: ZoneInfo) -> bool:
    """Whether a one-time job was only tried out by hand, with its scheduled time still ahead."""
    return trigger != "schedule" and not job.is_recurring and to_timestamp(job.scheduled_time, tz) > clock.time()


def _apply_outcome(
    job: ScheduledJob, status: str, message: str | None, started_ts: int | None, still_due: bool = False
) -> None:
    job.last_run_status = status
    job.last_run_error = message if status != "completed" else None
    job.last_run_ts = started_ts
    if job.is_recurring or still_due:
        job.status = "pending"
        job.error_message = None
    else:
        job.status = ONE_TIME_STATUS[status]
        job.error_message = message if status in ("failed", "missed") else None


async def _prune_history(session: AsyncSession) -> None:
    await session.flush()
    newest = select(JobRun.id).order_by(JobRun.started_ts.desc()).limit(HISTORY_LIMIT)
    await session.execute(delete(JobRun).where(JobRun.id.not_in(newest), JobRun.status != "running"))


async def _add_finished_record(
    session: AsyncSession, job: ScheduledJob, status: str, message: str, scheduled_ts: int | None
) -> None:
    """History entry for a timer that never led to playback."""
    now = int(clock.time())
    session.add(JobRun(
        job_id=job.id,
        job_name=job.name,
        trigger="schedule",
        status=status,
        message=message,
        media_provider=job.media_provider,
        scheduled_ts=scheduled_ts,
        started_ts=now,
        finished_ts=now,
    ))
    await _prune_history(session)


async def _pass_over(session: AsyncSession, job: ScheduledJob, scheduled_ts: int, reason: str) -> None:
    """Record that a job did not play at its time: missed, or skipped if the user wanted that."""
    status = "missed"
    if job.skip_next and job.is_recurring:
        job.skip_next = False
        status, reason = "skipped", "Skipped as requested"
    logger.warning(f"Job {job.id} ({job.name}) {status}: {reason}")
    await _add_finished_record(session, job, status, reason, scheduled_ts)
    _apply_outcome(job, status, reason, scheduled_ts)


@uninterrupted
async def execute_playback(job_db_id: str, **_legacy) -> None:
    """
    Timer callback: hand the job to a managed run and return promptly.
    Timers created by older versions carry more arguments, which the database supersedes.
    """
    timer = current_job.get(None)
    due = int(timer.scheduled_fire_time.timestamp() if timer and timer.scheduled_fire_time else clock.time())
    try:
        async with AsyncSessionLocal() as session:
            job = await session.get(ScheduledJob, job_db_id)
            if job is None or not _is_armed(job):
                logger.warning(f"Removing the timer of job {job_db_id}, which is gone or no longer due")
                await disarm_job(job_db_id)
                return
            if job.skip_next and job.is_recurring:
                await _pass_over(session, job, due, "")
                await session.commit()
                return
        logger.info(f"Timer fired for job {job.id} ({job.name})")
        await start_run(job_db_id, "schedule", due)
    except JobRunningError:
        async with AsyncSessionLocal() as session:
            await _add_finished_record(session, job, "skipped", "It was already playing", due)
            await session.commit()
    except JobNotFoundError:
        logger.info(f"Job {job_db_id} was deleted as its timer fired")
    except Exception as e:
        logger.exception(f"Could not start job {job_db_id}")
        async with AsyncSessionLocal() as session:
            job = await session.get(ScheduledJob, job_db_id)
            if job and not active_run(job_db_id):
                await _add_finished_record(session, job, "failed", _describe(e), due)
                _apply_outcome(job, "failed", _describe(e), due)
                await session.commit()


async def recover_runs() -> None:
    """Pick up the run a previous process was in the middle of, and close any others."""
    now = int(clock.time())
    recovered: PlaybackRun | None = None
    async with AsyncSessionLocal() as session:
        tz = get_timezone(await get_active_settings(session))
        records = (await session.execute(
            select(JobRun).where(JobRun.status == "running").order_by(JobRun.started_ts.desc())
        )).scalars().all()
        for record in records:
            job = await session.get(ScheduledJob, record.job_id) if record.job_id else None
            watching = record.stage in WATCHING_STAGES and record.resume_state
            if job and not recovered and (watching or now - record.started_ts <= MISFIRE_GRACE):
                recovered = PlaybackRun(job, record)
                recovered.resume_from(record)
                recovered.warning = job.warning
                job.status = "running"
                logger.info(f"{'Resuming' if recovered.monitor else 'Restarting'} '{job.name}' after an app restart")
                continue
            record.status = "failed"
            record.finished_ts = now
            record.resume_state = None
            record.message = "The app restarted while this was running"
            if job and not (recovered and recovered.job_id == job.id):
                still_due = _is_still_due(job, record.trigger, tz)
                _apply_outcome(job, "failed", record.message, record.started_ts, still_due)

        # Versions before 1.3 kept no run records, so there is nothing to resume from
        stuck = (await session.execute(select(ScheduledJob).where(ScheduledJob.status == "running"))).scalars().all()
        for job in stuck:
            if not (recovered and recovered.job_id == job.id):
                message = "The app restarted while this was running"
                await _add_finished_record(session, job, "failed", message, None)
                _apply_outcome(job, "failed", message, now)
        await session.commit()
    if recovered:
        _launch(recovered)


# --- Timers ---
scheduler: AsyncScheduler | None = None
_host_task: asyncio.Task | None = None
_stopping: asyncio.Event | None = None


def _timer_id(job_id: str) -> str:
    return f"{TIMER_PREFIX}{job_id}"


def _is_armed(job: ScheduledJob) -> bool:
    """Whether the job should have a timer."""
    return bool(job.enabled) and (job.is_recurring or job.status == "pending")


def is_scheduler_running() -> bool:
    return scheduler is not None and scheduler.state is RunState.started


async def count_timers() -> int:
    if not is_scheduler_running():
        return 0
    return sum(1 for timer in await scheduler.get_schedules() if timer.next_fire_time)


async def arm_job(job: ScheduledJob, tz: ZoneInfo, after: float | None = None) -> None:
    """Set the job's timer, replacing any previous one, or remove it if none is wanted."""
    if not _is_armed(job):
        await disarm_job(job.id)
        return
    if scheduler is None:
        raise SchedulerUnavailableError("The scheduler is not running, so no timer could be set")
    if job.is_recurring:
        trigger = RecurringTrigger(*_recurrence(job), tz, clock.time() if after is None else after)
    else:
        trigger = DateTrigger(datetime.fromtimestamp(to_timestamp(job.scheduled_time, tz), tz))
    await scheduler.add_schedule(
        execute_playback,
        trigger,
        id=_timer_id(job.id),
        kwargs={"job_db_id": job.id},
        misfire_grace_time=MISFIRE_GRACE,
        conflict_policy=ConflictPolicy.replace,
    )


async def disarm_job(job_id: str) -> None:
    """Remove a job's timer. One left behind is harmless: it checks the database when it fires."""
    if scheduler is None:
        return
    try:
        await scheduler.remove_schedule(_timer_id(job_id))
    except Exception as e:
        logger.warning(f"Could not remove the timer of job {job_id}: {e}")


async def rearm_all_jobs() -> None:
    """Move every timer to the current time zone; the displayed wall-clock times stay the same."""
    async with AsyncSessionLocal() as session:
        tz = get_timezone(await get_active_settings(session))
        for job in (await session.execute(select(ScheduledJob))).scalars().all():
            if not _is_armed(job):
                continue
            scheduled = to_timestamp(job.scheduled_time, tz)
            if not job.is_recurring and scheduled <= clock.time():
                await _pass_over(session, job, scheduled, "This time had already passed in the new time zone")
            await arm_job(job, tz)
        await session.commit()


async def _reconcile_timers() -> None:
    """
    Make the timers match the database before any of them can fire.

    Catches up on what came due while the app was down: within the grace period it plays
    right away, otherwise it is recorded as missed.
    """
    now = clock.time()
    due: dict[str, int] = {}
    for queued in await scheduler.get_jobs():
        # Fired, but the previous process ended before finishing it. Left alone, it would
        # run a second time once its lock expires.
        if queued.schedule_id and queued.scheduled_fire_time:
            due[queued.schedule_id] = int(queued.scheduled_fire_time.timestamp())
        await scheduler.data_store.release_job(
            scheduler.identity, queued, JobResult.from_job(queued, JobOutcome.cancelled)
        )
    timers = await scheduler.get_schedules()
    for timer in timers:
        if timer.next_fire_time and timer.next_fire_time.timestamp() <= now:
            due[timer.id] = int(timer.next_fire_time.timestamp())

    armed: set[str] = set()
    async with AsyncSessionLocal() as session:
        tz = get_timezone(await get_active_settings(session))
        for job in (await session.execute(select(ScheduledJob))).scalars().all():
            if job.is_recurring and job.status not in ("pending", "running"):
                # Older versions left a recurring job "failed" for good after one bad run
                started = to_timestamp(job.started_at, tz) if job.started_at else None
                _apply_outcome(job, "failed", job.error_message, started)
            if not _is_armed(job):
                continue
            timer_id = _timer_id(job.id)
            try:
                await disarm_job(job.id)  # Replacing alone would keep a crashed process's lock on it
                await _rearm_after_downtime(session, job, tz, due.get(timer_id), now)
            except ValueError as e:
                job.enabled = False
                job.warning = f"Turned off because its schedule is invalid ({e}). Edit it to fix this."
                logger.error(f"Job {job.id} ({job.name}) has an invalid schedule: {e}")
            if _is_armed(job):
                armed.add(timer_id)
        await session.commit()

    for timer in timers:
        if timer.id not in armed:
            logger.info(f"Removing orphaned timer {timer.id}")
            await scheduler.remove_schedule(timer.id)
    logger.info(f"{len(armed)} timer(s) set")


async def _rearm_after_downtime(
    session: AsyncSession, job: ScheduledJob, tz: ZoneInfo, due: int | None, now: float
) -> None:
    reason = "The scheduler was not running at the scheduled time"
    if not job.is_recurring:
        scheduled = to_timestamp(job.scheduled_time, tz)
        if scheduled < now - MISFIRE_GRACE:
            await _pass_over(session, job, scheduled, reason)
        else:
            await arm_job(job, tz)
        return

    after = now
    if due is not None and not await _has_run(session, job.id, due):
        occurrence = due
        for _ in range(20):  # Enough history for a long outage, and a bound if the clock was wrong
            if occurrence >= now - MISFIRE_GRACE:
                break
            await _pass_over(session, job, occurrence, reason)
            occurrence = int(next_occurrence(*_recurrence(job), tz, occurrence).timestamp())
        after = max(occurrence - 1, now - MISFIRE_GRACE)
    await arm_job(job, tz, after)


async def _has_run(session: AsyncSession, job_id: str, scheduled_ts: int) -> bool:
    query = select(JobRun.id).where(JobRun.job_id == job_id, JobRun.scheduled_ts == scheduled_ts).limit(1)
    return (await session.execute(query)).first() is not None


async def _on_timer_released(event: JobReleased) -> None:
    """APScheduler silently drops a timer that starts too late; leave a trace of it."""
    if event.outcome is not JobOutcome.missed_start_deadline or not event.schedule_id:
        return
    async with AsyncSessionLocal() as session:
        job = await session.get(ScheduledJob, event.schedule_id.removeprefix(TIMER_PREFIX))
        if job and _is_armed(job):
            await _pass_over(session, job, int(event.scheduled_start.timestamp()), "The timer fired too late")
            await session.commit()


def _create_scheduler() -> tuple[AsyncScheduler, AsyncEngine]:
    engine = create_async_engine(get_db_url(TIMER_DB), echo=False)
    enable_sqlite_pragmas(engine)
    return AsyncScheduler(data_store=SQLAlchemyDataStore(engine)), engine


def _is_timer_db_corrupt() -> bool:
    """Checked before APScheduler opens the file, as a failed connection of its own is never closed."""
    path = os.path.join(get_data_dir(), TIMER_DB)
    if not os.path.exists(path):
        return False
    conn = sqlite3.connect(path, timeout=2)
    try:
        return conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
    except sqlite3.OperationalError:
        return False  # Merely busy or inaccessible
    except sqlite3.DatabaseError:
        return True
    finally:
        conn.close()


def _set_aside_timer_db() -> None:
    """Timers can be rebuilt from the app database, so an unreadable timer store is expendable."""
    for suffix in ("", "-wal", "-shm"):
        path = os.path.join(get_data_dir(), TIMER_DB + suffix)
        if os.path.exists(path):
            os.replace(path, f"{path}.broken")
            logger.error(f"Unreadable timer store set aside as {path}.broken")


async def _supervise(instance: AsyncScheduler) -> None:
    """Return when asked to stop; raise if timers have stopped working."""
    while True:
        try:
            await asyncio.wait_for(_stopping.wait(), SUPERVISE_INTERVAL)
            return
        except asyncio.TimeoutError:
            pass
        if instance.state is not RunState.started:
            raise RuntimeError("APScheduler stopped unexpectedly")
        # It sleeps on the monotonic clock, so it oversleeps if the system time is corrected
        upcoming = await instance.data_store.get_next_schedule_run_time()
        if upcoming and (datetime.now(timezone.utc) - upcoming).total_seconds() > SUPERVISE_INTERVAL:
            raise RuntimeError(f"A timer due at {upcoming} did not fire")
        await _arm_missing_timers()


async def _arm_missing_timers() -> None:
    timers = {timer.id for timer in await scheduler.get_schedules()}
    async with AsyncSessionLocal() as session:
        tz = get_timezone(await get_active_settings(session))
        for job in (await session.execute(select(ScheduledJob))).scalars().all():
            if _is_armed(job) and _timer_id(job.id) not in timers:
                logger.error(f"Job {job.id} ({job.name}) had lost its timer; setting it again")
                await arm_job(job, tz)


async def _host_scheduler(ready: asyncio.Event) -> None:
    """
    Own the APScheduler instance for the life of the app, replacing it if it crashes.
    An exception inside APScheduler ends it for good, which would silently stop every timer.
    """
    global scheduler
    failures = 0
    while not _stopping.is_set():
        engine = None
        try:
            if failures == 2 or await asyncio.to_thread(_is_timer_db_corrupt):
                _set_aside_timer_db()
            instance, engine = _create_scheduler()
            async with instance:
                scheduler = instance
                instance.subscribe(_on_timer_released, JobReleased)
                await _reconcile_timers()
                await instance.start_in_background()
                logger.info("APScheduler started")
                ready.set()
                failures = 0
                await _supervise(instance)
        except Exception:
            failures += 1
            logger.critical("The scheduler failed and will be restarted", exc_info=True)
        finally:
            scheduler = None
            if engine is not None:
                await engine.dispose()
        if failures:
            try:
                await asyncio.wait_for(_stopping.wait(), min(2 ** failures, 60))
            except asyncio.TimeoutError:
                pass


async def start_scheduler() -> None:
    """Recover interrupted runs, then set and start all timers."""
    global _host_task, _stopping, _run_lock
    _run_lock = asyncio.Lock()
    try:
        await recover_runs()
    except Exception:
        logger.critical("Could not recover interrupted runs", exc_info=True)
    _stopping = asyncio.Event()
    ready = asyncio.Event()
    _host_task = asyncio.create_task(_host_scheduler(ready), name="scheduler-host")
    try:
        await asyncio.wait_for(ready.wait(), 30)
    except asyncio.TimeoutError:
        logger.critical("The scheduler is not running yet; it keeps trying in the background")


async def stop_scheduler() -> None:
    """Stop the timers and let go of the active run, leaving it to be resumed on the next start."""
    global _host_task, _active
    if _host_task:
        _stopping.set()
        await asyncio.wait({_host_task}, timeout=20)
        _host_task = None
    run = _active
    if run:
        if run.outcome is None:
            run.task.cancel()
        await asyncio.wait({run.task}, timeout=20)
        if run.outcome is None:
            await run.save()
        _active = None
    logger.info("Scheduler stopped")
