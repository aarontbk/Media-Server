"""Timers, run by the real APScheduler, and how they are reconciled with the database."""
import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from apscheduler import RunState
from apscheduler.triggers.date import DateTrigger

from app import database
from app import scheduler as sched
from app.config import get_data_dir, save_active_settings
from app.models import ScheduledJob
from test_core_support import HOUR, TZ, until, world  # noqa: F401


async def timers():
    """{timer id: next fire time in epoch seconds}"""
    return {t.id: t.next_fire_time and t.next_fire_time.timestamp() for t in await sched.scheduler.get_schedules()}


async def left_behind(*timers, jobs=()):
    """Timers in the store as if a previous process had set them, without anything firing."""
    instance, engine = sched._create_scheduler()
    async with instance:
        for timer_id, trigger, kwargs in timers:
            await instance.add_schedule(sched.execute_playback, trigger, id=timer_id, kwargs=kwargs)
        for kwargs in jobs:
            await instance.add_job(sched.execute_playback, kwargs=kwargs)
    await engine.dispose()


def at(offset):
    return DateTrigger(datetime.now(timezone.utc) + timedelta(seconds=offset))


def daily(offset, **fields):
    """Fields of a daily job, whose time of day is some seconds from now."""
    moment = datetime.fromtimestamp(time.time() + offset, TZ)
    return dict(schedule_type="daily", time_of_day=moment.strftime("%H:%M"), **fields)


async def test_due_job_plays_on_time(world):
    job = await world.add_job(scheduled_time=world.local(2))
    await sched.start_scheduler()
    due = sched.to_timestamp(job.scheduled_time, TZ)
    assert await timers() == {f"playback_{job.id}": due}
    assert await sched.count_timers() == 1
    await until(lambda: world.tv.calls[-1:] == ["sleep"])
    await world.finish()
    job = await world.job(job.id)
    run, = await world.runs()
    assert (job.status, run.trigger, run.status, run.scheduled_ts) == ("completed", "schedule", "completed", due)
    assert due <= time.time() <= due + 8
    await until(lambda: sched.scheduler is not None)
    assert await timers() == {}


async def test_recurring_job_fires_and_stays_armed(world, monkeypatch):
    job = await world.add_job(**daily(HOUR))
    await sched.start_scheduler()
    due = int(time.time()) + 2  # Whole seconds, like real occurrences

    def soon(time_of_day, days, tz, after):
        return datetime.fromtimestamp(due if after < due else due + 86400, tz)

    monkeypatch.setattr(sched, "next_occurrence", soon)
    await sched.arm_job(job, TZ)
    runs = await until(lambda: world.runs(status="completed"))
    job = await world.job(job.id)
    assert (job.status, job.last_run_status, len(runs)) == ("pending", "completed", 1)
    assert (await timers())[f"playback_{job.id}"] == due + 86400


async def test_startup_makes_timers_match_the_database(world):
    future = await world.add_job(name="future")
    weekly = await world.add_job(name="weekly", schedule_type="weekly", days_of_week="fri", time_of_day="20:30")
    failed = await world.add_job(name="failed", status="failed", error_message="No TV", **daily(HOUR))
    past = await world.add_job(name="past", scheduled_time=world.local(-HOUR))
    disabled = await world.add_job(name="disabled", enabled=False, **daily(HOUR))
    done = await world.add_job(name="done", status="completed")
    invalid = await world.add_job(name="invalid", schedule_type="daily", time_of_day="25:99")
    legacy = {"job_db_id": weekly.id, "item_id": "m1", "item_type": "Movie", "target_type": "media"}
    await left_behind(
        ("playback_gone", at(HOUR), {"job_db_id": "gone"}),
        ("turn_off_gone", at(HOUR), {"job_db_id": "gone"}),
        (f"playback_{disabled.id}", at(HOUR), {"job_db_id": disabled.id}),
        (f"playback_{done.id}", at(HOUR), {"job_db_id": done.id}),
        (f"playback_{weekly.id}", at(9 * HOUR), legacy),
    )
    await sched.start_scheduler()

    armed = await timers()
    assert set(armed) == {f"playback_{job.id}" for job in (future, weekly, failed)}
    assert datetime.fromtimestamp(armed[f"playback_{weekly.id}"], TZ).strftime("%a %H:%M") == "Fri 20:30"
    schedule = await sched.scheduler.get_schedule(f"playback_{weekly.id}")
    assert schedule.kwargs == {"job_db_id": weekly.id} and schedule.misfire_grace_time == timedelta(minutes=5)

    failed = await world.job(failed.id)
    assert (failed.status, failed.last_run_status, failed.last_run_error) == ("pending", "failed", "No TV")
    past = await world.job(past.id)
    assert (past.status, past.last_run_status) == ("missed", "missed")
    assert [run.status for run in await world.runs(job_id=past.id)] == ["missed"]
    invalid = await world.job(invalid.id)
    assert not invalid.enabled and "invalid" in invalid.warning
    assert world.tv.calls == []


async def test_one_time_job_missed_by_two_minutes_still_plays(world):
    job = await world.add_job(scheduled_time=world.local(-120))
    await sched.start_scheduler()
    await until(lambda: world.runs(status="completed"))
    assert (await world.job(job.id)).status == "completed"


async def test_recurring_run_missed_during_downtime_is_recorded(world):
    job = await world.add_job(**daily(-HOUR))
    due = sched.next_occurrence(job.time_of_day, None, TZ, time.time() - 50 * HOUR).timestamp()
    await left_behind((f"playback_{job.id}", DateTrigger(datetime.fromtimestamp(due, TZ)), {"job_db_id": job.id}))
    await sched.start_scheduler()
    missed = await world.runs(status="missed")
    assert [run.scheduled_ts for run in missed][0] == due and len(missed) == 3
    job = await world.job(job.id)
    assert (job.status, job.last_run_status) == ("pending", "missed")
    assert (await timers())[f"playback_{job.id}"] > time.time()

    await sched.stop_scheduler()
    await sched.start_scheduler()
    assert len(await world.runs()) == 3  # Not recorded again


async def test_recurring_run_due_minutes_ago_plays_after_a_restart(world):
    job = await world.add_job(**daily(-90))
    due = sched.next_occurrence(job.time_of_day, None, TZ, time.time() - 200).timestamp()
    await left_behind((f"playback_{job.id}", DateTrigger(datetime.fromtimestamp(due, TZ)), {"job_db_id": job.id}))
    await sched.start_scheduler()
    run, = await until(lambda: world.runs(status="completed"))
    assert run.scheduled_ts == due
    assert (await timers())[f"playback_{job.id}"] > time.time() + 23 * HOUR


async def test_run_that_already_happened_is_not_repeated(world):
    """The process died after playing, but before APScheduler had moved the timer on."""
    job = await world.add_job(**daily(-90))
    due = sched.next_occurrence(job.time_of_day, None, TZ, time.time() - 200).timestamp()
    await left_behind((f"playback_{job.id}", DateTrigger(datetime.fromtimestamp(due, TZ)), {"job_db_id": job.id}))
    await sched.start_run(job.id, "schedule", int(due))
    await world.finish()
    await sched.start_scheduler()
    assert (await timers())[f"playback_{job.id}"] > time.time() + 23 * HOUR
    await asyncio.sleep(0.3)
    assert len(await world.runs()) == 1


async def test_queued_firing_of_a_crashed_process_does_not_run_twice(world):
    job = await world.add_job(status="completed")
    await left_behind(jobs=[{"job_db_id": job.id}])
    await sched.start_scheduler()
    assert await sched.scheduler.get_jobs() == []
    await asyncio.sleep(0.3)
    assert await world.runs() == [] and world.tv.calls == []


async def test_timer_without_a_job_removes_itself(world):
    await sched.start_scheduler()
    await sched.scheduler.add_schedule(
        sched.execute_playback, at(0.3), id="playback_gone", kwargs={"job_db_id": "gone", "item_id": "m1"}
    )
    await sched.scheduler.add_schedule(
        sched.execute_playback, sched.RecurringTrigger("20:00", None, TZ, time.time()), id="playback_gone2",
        kwargs={"job_db_id": "gone2"},
    )
    await sched.execute_playback("gone2", item_id="legacy", auto_turn_off=True)
    await asyncio.sleep(0.6)
    assert await timers() == {} and world.tv.calls == []


async def test_disabled_and_deleted_jobs_do_not_fire(world):
    job = await world.add_job(enabled=False)
    await sched.execute_playback(job.id)
    assert await world.runs() == []


async def test_skip_next(world):
    job = await world.add_job(skip_next=True, **daily(HOUR))
    first = sched.next_occurrence(job.time_of_day, None, TZ, time.time())
    assert sched.next_run(job, TZ).timestamp() == pytest.approx(first.timestamp() + 24 * HOUR, abs=HOUR)
    await sched.execute_playback(job.id)
    run, = await world.runs()
    job = await world.job(job.id)
    assert (run.status, run.message, job.skip_next, job.last_run_status) == (
        "skipped", "Skipped as requested", False, "skipped",
    )
    assert world.tv.calls == []
    assert sched.next_run(job, TZ) == first


async def test_firing_too_late_is_recorded(world, monkeypatch):
    monkeypatch.setattr(sched, "MISFIRE_GRACE", 1)
    await sched.start_scheduler()
    job = await world.add_job(scheduled_time=world.local(-30))
    await sched.arm_job(job, TZ)
    await until(lambda: world.runs(status="missed"))
    assert (await world.job(job.id)).status == "missed"
    assert world.tv.calls == []


async def test_time_zone_change_moves_timers_not_clock_times(world):
    daily_job = await world.add_job(schedule_type="daily", time_of_day="20:00")
    once = await world.add_job(scheduled_time=world.local(48 * HOUR))
    passed = await world.add_job(scheduled_time=world.local(HOUR))
    await sched.start_scheduler()
    before = await timers()
    async with database.AsyncSessionLocal() as session:
        await save_active_settings(session, {"app_timezone": "Asia/Tokyo"})
    await sched.rearm_all_jobs()
    after = await timers()
    tokyo = sched.ZoneInfo("Asia/Tokyo")
    assert datetime.fromtimestamp(after[f"playback_{daily_job.id}"], tokyo).strftime("%H:%M") == "20:00"
    assert before[f"playback_{once.id}"] - after[f"playback_{once.id}"] in (6 * HOUR, 7 * HOUR)
    assert (await world.job(once.id)).scheduled_time == once.scheduled_time
    assert f"playback_{passed.id}" not in after
    assert (await world.job(passed.id)).status == "missed"


async def test_timers_survive_a_crash_of_apscheduler(world, monkeypatch):
    monkeypatch.setattr(sched, "SUPERVISE_INTERVAL", 0.2)
    job = await world.add_job(scheduled_time=world.local(4))
    await sched.start_scheduler()
    crashed = sched.scheduler

    async def broken(*_):
        raise OSError("disk I/O error")

    monkeypatch.setattr(crashed.data_store, "acquire_schedules", broken)
    await sched.arm_job(job, TZ)  # Wakes its loop up, which then dies
    await until(lambda: crashed.state is not RunState.started)
    await until(lambda: sched.is_scheduler_running() and sched.scheduler is not crashed)
    await until(lambda: world.runs(status="completed"))
    assert (await world.job(job.id)).status == "completed"


async def test_lost_timer_is_set_again(world, monkeypatch):
    monkeypatch.setattr(sched, "SUPERVISE_INTERVAL", 0.2)
    job = await world.add_job()
    await sched.start_scheduler()
    await sched.scheduler.remove_schedule(f"playback_{job.id}")
    await until(timers)
    assert list(await timers()) == [f"playback_{job.id}"]


async def test_timers_that_cannot_be_decoded_are_rebuilt(world):
    """The file is fine, but its contents make APScheduler fail."""
    job = await world.add_job()
    await left_behind((f"playback_{job.id}", at(HOUR), {"job_db_id": job.id}))
    path = Path(get_data_dir(), sched.TIMER_DB)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE schedules SET trigger = ?", (b"not a pickle",))
    conn.commit()
    conn.close()
    await sched.start_scheduler()
    assert list(await timers()) == [f"playback_{job.id}"]


async def test_corrupt_timer_store_is_rebuilt(world):
    path = Path(get_data_dir(), sched.TIMER_DB)
    path.write_bytes(b"garbage" * 1000)
    job = await world.add_job()
    await sched.start_scheduler()
    assert list(await timers()) == [f"playback_{job.id}"]
    assert Path(f"{path}.broken").exists()


async def test_no_timer_without_a_scheduler(world):
    job = await world.add_job()
    with pytest.raises(sched.SchedulerUnavailableError):
        await sched.arm_job(job, TZ)
    assert not sched.is_scheduler_running() and await sched.count_timers() == 0


async def test_unexpected_failure_to_start_is_recorded(world, monkeypatch):
    job = await world.add_job(schedule_type="daily", time_of_day="20:00")

    async def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(sched, "start_run", fail)
    await sched.execute_playback(job.id)
    async with database.AsyncSessionLocal() as session:
        job = await session.get(ScheduledJob, job.id)
    assert (job.status, job.last_run_status, job.last_run_error) == ("pending", "failed", "disk full")
    assert [run.status for run in await world.runs()] == ["failed"]
