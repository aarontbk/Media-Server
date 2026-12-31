"""Managed runs from start to finish, with a fake TV, player and clock."""
import asyncio
import json

from app import database
from app import scheduler as sched
from app.config import get_active_settings, save_active_settings
from app.media_provider import PlaybackError, PlaybackState
from app.models import PlaylistItem
from app.tv_controller import TVPrepResult
from test_core_support import HOUR, MINUTE, running, until, world  # noqa: F401


def prep_failed(message="The TV is off the network", **fields):
    return TVPrepResult(ok=False, message=message, state="offline", **fields)


# --- The normal case ---
async def test_movie_plays_and_the_tv_goes_to_sleep(world):
    job = await world.add_job(audio_language="heb", subtitle_enabled=True, subtitle_language="eng")
    started = world.clock.time()
    job, run = await world.play(job)
    assert (job.status, job.last_run_status, job.error_message, job.warning) == ("completed", "completed", None, None)
    assert (run.status, run.trigger, run.attempts, run.message, run.resume_state) == (
        "completed", "schedule", 1, None, None,
    )
    assert world.provider.calls == ["lookup", "wait 45", "play m1"]
    assert world.provider.tracks == {
        "audio_language": "heb", "subtitle_enabled": True, "subtitle_language": "eng",
    }
    assert world.tv.calls == ["prepare", "sleep"]
    assert 2 * HOUR <= world.clock.time() - started <= 2 * HOUR + 60
    assert job.runtime_minutes == 120
    assert sched.active_run() is None


async def test_stages_and_live_progress(world, monkeypatch):
    seen = []
    set_stage = sched.PlaybackRun._set_stage

    async def record(run, stage, message=None):
        seen.append(stage)
        await set_stage(run, stage, message)

    monkeypatch.setattr(sched.PlaybackRun, "_set_stage", record)
    live = {}

    def look():
        run = sched.active_run()
        live.update(stage=run.stage, title=run.now_playing, position=run.position_seconds,
                    duration=run.duration_seconds, left=run.turn_off_ts - world.clock.time())

    world.clock.after(HOUR, look)
    await world.play(await world.add_job())
    assert seen == ["connecting", "waking", "launching", "waiting_player", "starting", "confirming", "finishing"]
    assert (live["stage"], live["title"], live["duration"]) == ("playing", "Title m1", 2 * HOUR)
    assert abs(live["position"] - HOUR) <= 15
    assert abs(live["left"] - HOUR) <= 60


async def test_start_run_returns_before_the_tv_is_ready(world):
    world.tv.block = asyncio.Event()
    job = await world.add_job()
    await sched.start_run(job.id, "manual")
    await until(lambda: world.tv.calls == ["prepare"])
    assert (await world.job(job.id)).status == "running"
    assert sched.active_run(job.id).stage == "launching"
    world.tv.block.set()
    await world.finish()
    assert (await world.job(job.id)).status == "completed"


async def test_auto_turn_off_disabled_tracks_but_never_sleeps(world):
    world.provider.plays_next = ("other", HOUR)
    job, run = await world.play(await world.add_job(auto_turn_off=False))
    assert (job.status, job.turn_off_at) == ("completed", None)
    assert "sleep" not in world.tv.calls and "stop" not in world.provider.calls


async def test_job_plays_from_its_own_library(world):
    async with database.AsyncSessionLocal() as session:
        await save_active_settings(session, {"media_provider": "plex"})
    _, run = await world.play(await world.add_job(media_provider="jellyfin"))
    assert run.media_provider == "jellyfin"
    assert {cfg["media_provider"] for cfg in world.configs} == {"jellyfin"}


# --- Items ---
async def test_missing_playlist_items_are_skipped_with_a_warning(world):
    world.provider.library = {"a": 1000, "c": 1000}
    playlist = await world.add_playlist("a", "gone", "c")
    job, run = await world.play(await world.add_job(target_type="playlist", jellyfin_item_id=playlist.id))
    assert "play a,c" in world.provider.calls
    assert job.status == "completed"
    assert job.warning == "1 of 3 items are no longer in the library and were skipped"
    assert run.message == job.warning


async def test_nothing_left_to_play_fails_without_waking_the_tv(world):
    job, run = await world.play(await world.add_job(jellyfin_item_id="gone"))
    assert (job.status, run.status, run.attempts) == ("failed", "failed", 1)
    assert job.error_message == job.last_run_error == "This item is no longer in the Plex library"
    assert world.tv.calls == []


async def test_empty_and_deleted_playlists(world):
    empty = await world.add_playlist()
    job, _ = await world.play(await world.add_job(target_type="playlist", jellyfin_item_id=empty.id))
    assert job.error_message == "The playlist is empty"
    job, _ = await world.play(await world.add_job(target_type="playlist", jellyfin_item_id="nope"))
    assert job.error_message == "The playlist no longer exists"


async def test_several_items_without_a_playlist(world):
    world.provider.library = {"a": 1000, "b": None}
    await world.play(await world.add_job(jellyfin_item_id="a", item_ids=json.dumps(["a", "b"])))
    assert "play a,b" in world.provider.calls


# --- Retries ---
async def test_retries_until_the_tv_answers(world):
    world.tv.preps = [prep_failed(), prep_failed()]
    session, world.provider.session = world.provider.session, None
    begin = world.clock.monotonic()

    def tv_comes_up():
        world.provider.session = session

    world.clock.after(19, tv_comes_up)
    job, run = await world.play(await world.add_job())
    assert (run.status, run.attempts, job.attempts) == ("completed", 3, 3)
    assert world.provider.calls[:4] == ["lookup", "wait 10", "wait 10", "wait 45"]
    assert world.clock.monotonic() - begin >= 20


async def test_reports_the_tvs_own_message_after_three_attempts(world):
    world.tv.preps = [prep_failed() for _ in range(3)]
    world.provider.session = None
    begin = world.clock.monotonic()
    job, run = await world.play(await world.add_job())
    assert (job.status, run.attempts, run.stage) == ("failed", 3, "waiting_player")
    assert job.error_message == "The TV is off the network"
    assert world.clock.monotonic() - begin == 20  # 5 + 15
    assert "sleep" not in world.tv.calls  # We never woke it


async def test_unprepared_tv_is_fine_if_the_player_is_there(world):
    world.tv.preps = [prep_failed("ADB is not configured")]
    job, run = await world.play(await world.add_job())
    assert (job.status, run.attempts) == ("completed", 1)


async def test_failed_start_puts_a_tv_we_woke_back_to_sleep(world):
    world.provider.accepts = PlaybackError("The player refused")
    job, run = await world.play(await world.add_job())
    assert (job.status, job.error_message, run.stage) == ("failed", "The player refused", "starting")
    assert world.tv.calls == ["prepare"] * 3 + ["sleep"]


async def test_failed_start_leaves_a_tv_that_was_already_on(world):
    world.tv.awake = True
    world.provider.accepts = False
    job, _ = await world.play(await world.add_job())
    assert job.status == "failed" and "sleep" not in world.tv.calls


async def test_failed_start_without_auto_turn_off_leaves_the_tv_on(world):
    world.provider.accepts = False
    await world.play(await world.add_job(auto_turn_off=False))
    assert "sleep" not in world.tv.calls


async def test_library_lookup_is_retried(world):
    world.provider.unreachable = 2
    job, run = await world.play(await world.add_job())
    assert (job.status, run.attempts) == ("completed", 3)


async def test_unexpected_errors_are_retried_and_reported(world):
    world.provider.accepts = KeyError("boom")
    job, run = await world.play(await world.add_job())
    assert (job.status, run.attempts) == ("failed", 3)


async def test_accepted_command_that_never_plays_is_a_failure(world):
    world.provider.starts = False
    job, run = await world.play(await world.add_job())
    assert (run.attempts, run.stage) == (3, "confirming")
    assert job.error_message == "The TV accepted the play command, but playback did not start"


async def test_slow_start_is_noticed_by_the_next_attempt(world):
    world.provider.starts = False
    world.clock.after(48, lambda: world.provider.switch_to("m1", 2 * HOUR))
    job, run = await world.play(await world.add_job())
    assert (job.status, run.attempts) == ("completed", 2)
    assert world.provider.calls.count("play m1") == 1  # Not restarted from the beginning


async def test_other_content_does_not_confirm_playback(world):
    world.provider.starts = False
    world.provider.switch_to("other", 9 * HOUR)
    job, _ = await world.play(await world.add_job())
    assert job.status == "failed"


async def test_silent_player_is_trusted_for_the_expected_time(world):
    world.provider.override = PlaybackState("unknown")
    begin = world.clock.monotonic()
    job, _ = await world.play(await world.add_job())
    assert job.status == "completed" and "could not be confirmed" in job.warning
    assert 2 * HOUR + 150 <= world.clock.monotonic() - begin <= 2 * HOUR + 300
    assert world.tv.calls == ["prepare", "sleep"]


async def test_corrected_tv_address_applies_to_the_next_attempt(world):
    world.tv.preps = [prep_failed()]
    session, world.provider.session = world.provider.session, None
    job = await world.add_job()
    await sched.start_run(job.id, "manual")
    async with database.AsyncSessionLocal() as db:
        await save_active_settings(db, {"tv_ip": "10.0.0.9"})
    world.provider.session = session
    await world.finish()
    assert world.configs[-1]["tv_ip"] == "10.0.0.9"


# --- Endings ---
async def test_paused_movie_is_not_cut_off(world):
    world.clock.after(HOUR, world.provider.pause)
    world.clock.after(HOUR + 50 * MINUTE, world.provider.resume)
    begin = world.clock.monotonic()
    job, _ = await world.play(await world.add_job())
    assert job.status == "completed"
    assert world.clock.monotonic() - begin >= 2 * HOUR + 50 * MINUTE


async def test_pause_limit_setting_is_used(world):
    async with database.AsyncSessionLocal() as session:
        await save_active_settings(session, {"pause_limit_minutes": 5})
    world.clock.after(600, world.provider.pause)
    begin = world.clock.monotonic()
    job, run = await world.play(await world.add_job())
    assert (job.status, run.status, run.message) == ("cancelled", "stopped", "Paused for 5 minutes")
    assert 890 <= world.clock.monotonic() - begin <= 930
    assert world.tv.calls[-1] == "sleep"


async def test_stopping_early_sleeps_after_a_wait_unless_another_app_is_in_use(world):
    world.clock.after(600, world.provider.quit)
    job, run = await world.play(await world.add_job(schedule_type="daily", time_of_day="20:00"))
    assert (job.status, job.last_run_status) == ("pending", "stopped")
    assert world.tv.calls == ["prepare", "sleep"]

    world.tv.other_app = True
    world.clock.after(600, world.provider.quit)
    job, run = await world.play(job)
    assert world.tv.calls == ["prepare", "sleep", "prepare"]
    assert "left on because another app is in use" in job.warning


async def test_viewer_taking_over_keeps_the_tv_on(world):
    world.clock.after(600, lambda: world.provider.switch_to("other", HOUR))
    job, run = await world.play(await world.add_job())
    assert (run.status, run.message) == ("stopped", "Something else was started on the TV")
    assert world.tv.calls == ["prepare"] and "stop" not in world.provider.calls


async def test_autoplay_is_stopped_before_sleeping(world):
    world.provider.plays_next = ("other", HOUR)
    job, _ = await world.play(await world.add_job())
    assert job.status == "completed"
    assert world.provider.calls[-1] == "stop" and world.tv.calls[-1] == "sleep"


async def test_sleep_is_retried_then_reported(world):
    world.tv.sleeps = [False, False, True]
    job, _ = await world.play(await world.add_job())
    assert world.tv.calls.count("sleep") == 3 and job.warning is None
    world.tv.sleeps = [False] * 3
    job, run = await world.play(await world.add_job())
    assert job.status == "completed"
    assert job.warning == run.message == "The TV could not be put to sleep: No answer"


async def test_playlist_survives_gaps_between_items(world):
    world.provider.library = {"a": 1000, "b": 1000}
    playlist = await world.add_playlist("a", "b")

    def gap():
        rest = world.provider.queue[1:]
        world.provider.quit()
        world.clock.after(60, lambda: (setattr(world.provider, "queue", rest), world.provider.resume()))

    world.clock.after(995, gap)
    begin = world.clock.monotonic()
    job, _ = await world.play(await world.add_job(target_type="playlist", jellyfin_item_id=playlist.id))
    assert job.status == "completed" and world.clock.monotonic() - begin >= 2000


async def test_monitor_crash_never_sleeps_the_tv(world, monkeypatch):
    def broken(*_):
        raise ZeroDivisionError("bug")

    monkeypatch.setattr(sched.PlaybackMonitor, "observe", broken)
    job, _ = await world.play(await world.add_job())
    assert job.status == "failed" and world.tv.calls == ["prepare"]


async def test_pairing_token_is_saved(world):
    world.tv.token = "paired"
    await world.play(await world.add_job())
    async with database.AsyncSessionLocal() as session:
        assert (await get_active_settings(session))["samsung_ws_token"] == "paired"


# --- Stopping and replacing ---
async def test_newest_run_wins(world):
    first = await running(world, name="First")
    second = await world.add_job(name="Second")
    await sched.start_run(second.id, "schedule")
    assert sched.active_run(second.id) and not sched.active_run(first.id)
    old = await world.job(first.id)
    assert (old.status, old.last_run_status, old.last_run_error) == ("cancelled", "stopped", 'Replaced by "Second"')
    assert "sleep" not in world.tv.calls and "stop" not in world.provider.calls
    world.gate.set()
    await world.finish()
    assert (await world.job(second.id)).status == "completed"
    assert world.tv.calls.count("sleep") == 1


async def test_replacement_that_fails_still_undoes_our_wake_up(world):
    await running(world)
    world.provider.accepts = False
    job, _ = await world.play(await world.add_job())
    assert job.status == "failed" and world.tv.calls[-1] == "sleep"


async def test_same_job_cannot_run_twice(world):
    job = await running(world, schedule_type="daily", time_of_day="20:00")
    await sched.execute_playback(job.id)
    assert sched.active_run(job.id)
    skipped = await world.runs(job_id=job.id, status="skipped")
    assert [run.message for run in skipped] == ["It was already playing"]
    assert (await world.job(job.id)).last_run_status is None


async def test_stop_cancels_the_monitor_and_the_player(world):
    job = await running(world)
    assert await sched.stop_run(job.id, "Stopped by the user", stop_player=True)
    assert world.provider.calls[-1] == "stop" and "sleep" not in world.tv.calls
    assert ((await world.job(job.id)).status, sched.active_run()) == ("cancelled", None)
    assert not await sched.stop_run(job.id, "again")
    world.gate.set()
    await asyncio.sleep(0.05)
    assert "sleep" not in world.tv.calls


async def test_stop_and_sleep_on_request_ignores_other_apps(world):
    world.tv.other_app = True
    job = await running(world)
    await sched.stop_run(job.id, "Stopped by the user", stop_player=True, sleep_tv=True)
    assert world.tv.calls[-1] == "sleep"
    assert (await world.job(job.id)).turn_off_at is not None


async def test_stop_falls_back_to_the_remote(world):
    world.provider.stops = False
    job = await running(world)
    await sched.stop_run(job.id, "Stopped by the user", stop_player=True)
    assert world.tv.calls[-1] == "stop_media"


async def test_stop_while_waking(world):
    world.tv.block = asyncio.Event()
    job = await world.add_job(scheduled_time=world.local(-1))
    await sched.start_run(job.id, "manual")
    await until(lambda: world.tv.calls)
    await sched.stop_run(job.id, "Stopped by the user", stop_player=True)
    assert (await world.job(job.id)).status == "cancelled"
    assert world.provider.calls == ["lookup"]


async def test_history_is_pruned(world, monkeypatch):
    monkeypatch.setattr(sched, "HISTORY_LIMIT", 3)
    job = await world.add_job(schedule_type="daily", time_of_day="20:00", jellyfin_item_id="gone")
    for _ in range(6):
        await world.play(job)
        world.clock.wall += 5
    runs = await world.runs()
    assert len(runs) == 3
    assert max(run.started_ts for run in runs) >= world.clock.time() - 10


# --- App restarts ---
async def restart(world):
    await sched.stop_scheduler()
    world.clock.sleep = type(world.clock).sleep.__get__(world.clock)
    await sched.recover_runs()


async def test_shutdown_does_not_fail_the_run_and_restart_resumes_it(world):
    job = await running(world)
    await sched.stop_scheduler()
    assert (await world.job(job.id)).status == "running"
    assert [run.status for run in await world.runs()] == ["running"]
    world.clock.wall += 120
    world.clock.mono += 120
    await restart(world)
    assert sched.active_run(job.id).monitor
    await world.finish()
    assert (await world.job(job.id)).status == "completed"
    assert world.provider.calls.count("play m1") == 1
    assert world.tv.calls == ["prepare", "sleep"]
    assert len(await world.runs()) == 1


async def test_restart_after_the_movie_ended_still_sleeps_the_tv(world):
    job = await running(world)
    await sched.stop_scheduler()
    world.clock.wall += 2 * HOUR + 600
    world.clock.mono += 2 * HOUR + 600
    await restart(world)
    await world.finish()
    assert (await world.job(job.id)).status == "completed"
    assert world.tv.calls == ["prepare", "sleep"]


async def test_restart_long_after_the_end_leaves_the_tv_alone(world):
    job = await running(world)
    await sched.stop_scheduler()
    world.clock.wall += 10 * HOUR
    world.clock.mono += 10 * HOUR
    await restart(world)
    await world.finish()
    job = await world.job(job.id)
    assert job.status == "completed" and "was not put to sleep" in job.warning
    assert "sleep" not in world.tv.calls


async def interrupted_while_waking(world, seconds_ago):
    world.tv.block = asyncio.Event()
    job = await world.add_job()
    await sched.start_run(job.id, "schedule")
    await until(lambda: world.tv.calls)
    await sched.stop_scheduler()
    world.tv.block = None
    world.clock.wall += seconds_ago
    await restart(world)
    await world.finish()
    return await world.job(job.id)


async def test_restart_repeats_a_run_interrupted_before_playback(world):
    job = await interrupted_while_waking(world, 60)
    assert job.status == "completed"
    assert len(await world.runs()) == 1


async def test_restart_fails_an_old_run_interrupted_before_playback(world):
    job = await interrupted_while_waking(world, 400)
    assert (job.status, job.error_message) == ("failed", "The app restarted while this was running")
    assert "play m1" not in world.provider.calls


async def test_jobs_left_running_by_older_versions_are_released(world):
    once = await world.add_job(status="running")
    daily = await world.add_job(status="running", schedule_type="daily", time_of_day="20:00")
    await restart(world)
    assert (await world.job(once.id)).status == "failed"
    daily = await world.job(daily.id)
    assert (daily.status, daily.last_run_status) == ("pending", "failed")
    assert len(await world.runs(status="failed")) == 2


async def test_deleted_items_order(world):
    """Playlist order decides the queue, not insertion."""
    world.provider.library = {"a": 100, "b": 100}
    playlist = await world.add_playlist("a")
    async with database.AsyncSessionLocal() as session:
        session.add(PlaylistItem(playlist_id=playlist.id, jellyfin_item_id="b", name="b", order=-1))
        await session.commit()
    await world.play(await world.add_job(target_type="playlist", jellyfin_item_id=playlist.id))
    assert "play b,a" in world.provider.calls


async def test_stopping_at_any_moment_leaves_the_database_usable(world):
    """aiosqlite keeps the database locked if it is cancelled in the middle of a transaction."""
    job = await world.add_job(schedule_type="daily", time_of_day="20:00")
    for steps in range(0, 90, 2):
        await sched.start_run(job.id, "manual")
        for _ in range(steps):
            await asyncio.sleep(0.0005)
        begin = asyncio.get_running_loop().time()
        await sched.stop_run(job.id, "Stopped by the user")
        assert asyncio.get_running_loop().time() - begin < 2
        assert (await world.job(job.id)).status == "pending"
    assert not await world.runs(status="running")
