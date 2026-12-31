"""The rules that decide when playback is over, and wall-clock arithmetic."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.media_provider import PlaybackState
from app.scheduler import (
    PlaybackMonitor, QueueItem, RecurringTrigger, next_occurrence, to_local, to_timestamp,
)

HOUR = 3600
TZ = ZoneInfo("Asia/Jerusalem")


class Player:
    """Feeds a monitor one report every ten seconds."""

    def __init__(self, *runtimes, pause_limit=HOUR, step=10):
        items = [QueueItem(f"i{n}", runtime) for n, runtime in enumerate(runtimes)]
        self.monitor = PlaybackMonitor(items, pause_limit, 0)
        self.runtimes = runtimes
        self.now = 0
        self.step = step

    def report(self, state, item=None, position=None, duration=None):
        self.now += self.step
        return self.monitor.observe(PlaybackState(state, item, None, position, duration), self.now)

    def play(self, item, start, end, state="playing"):
        """Play part of an item without the monitor ending the run."""
        for position in range(start, end, self.step):
            assert self.report(state, f"i{item}", position, self.runtimes[item]) is None

    def hold(self, state, seconds, **report):
        """Repeat a report until the monitor decides; returns (verdict, seconds it took)."""
        begin = self.now + self.step
        while self.now < begin + seconds:
            verdict = self.report(state, **report)
            if verdict:
                return verdict, self.now - begin
        return None, self.now - begin


def test_finished_movie_ends_after_thirty_idle_seconds():
    player = Player(2 * HOUR)
    player.play(0, 0, 2 * HOUR)
    verdict, waited = player.hold("idle", 600)
    assert (verdict.status, verdict.sleep_tv, waited) == ("completed", True, 30)


def test_credits_count_as_finished():
    player = Player(1000)
    player.play(0, 0, 910)
    assert player.hold("idle", 600)[0].status == "completed"


def test_stopping_early_waits_five_minutes():
    player = Player(2 * HOUR)
    player.play(0, 0, HOUR)
    verdict, waited = player.hold("idle", 900)
    assert (verdict.status, verdict.sleep_tv, waited) == ("stopped", True, 300)


def test_resuming_after_an_early_stop_continues():
    player = Player(2 * HOUR)
    player.play(0, 0, HOUR)
    assert player.hold("idle", 280)[0] is None
    player.play(0, HOUR, HOUR + 60)
    assert player.hold("idle", 280)[0] is None  # The wait starts again


def test_pause_keeps_the_tv_on_until_the_limit():
    player = Player(2 * HOUR, pause_limit=45 * 60)
    player.play(0, 0, HOUR)
    verdict, waited = player.hold("paused", 3 * HOUR, item="i0", position=HOUR, duration=2 * HOUR)
    assert (verdict.status, verdict.sleep_tv, waited) == ("stopped", True, 45 * 60)
    assert "45 minutes" in verdict.message


def test_resuming_resets_the_pause_limit_and_moves_the_end():
    player = Player(2 * HOUR, pause_limit=1800)
    player.play(0, 0, HOUR)
    end = player.monitor.expected_end()
    for _ in range(3):
        assert player.hold("paused", 1700, item="i0", position=HOUR, duration=2 * HOUR)[0] is None
        player.play(0, HOUR, HOUR + 20)
    assert player.monitor.expected_end() == pytest.approx(end + 3 * 1700, abs=120)
    player.play(0, HOUR, 2 * HOUR)  # Runs far past the original end without being cut off


def test_moving_the_position_while_paused_restarts_the_limit():
    player = Player(2 * HOUR, pause_limit=600)
    player.play(0, 0, 100)
    assert player.hold("paused", 590, item="i0", position=100, duration=2 * HOUR)[0] is None
    assert player.hold("paused", 590, item="i0", position=400, duration=2 * HOUR)[0] is None


@pytest.mark.parametrize("state", ["paused", "playing", "buffering"])
def test_player_parked_on_the_last_frame_is_finished(state):
    player = Player(HOUR)
    player.play(0, 0, HOUR - 10)
    verdict, waited = player.hold(state, 600, item="i0", position=HOUR - 5, duration=HOUR)
    assert (verdict.status, waited) == ("completed", 60)


def test_parked_at_the_end_of_an_earlier_item_is_a_pause():
    player = Player(HOUR, HOUR)
    player.play(0, 0, HOUR - 10)
    assert player.hold("paused", 600, item="i0", position=HOUR - 5, duration=HOUR)[0] is None


def test_gap_between_queue_items():
    player = Player(1000, 1000, 1000)
    player.play(0, 0, 1000)
    assert player.hold("idle", 110)[0] is None
    player.play(1, 0, 1000)
    verdict, waited = player.hold("idle", 600)
    assert (verdict.status, verdict.sleep_tv, waited) == ("stopped", True, 120)
    assert "item 2 of 3" in verdict.message


def test_whole_playlist_completes():
    player = Player(1000, 2000, 500)
    for index, runtime in enumerate(player.runtimes):
        player.play(index, 0, runtime)
        if index < 2:
            assert player.hold("idle", 20)[0] is None
    assert player.hold("idle", 600)[0].status == "completed"


def test_same_item_queued_twice():
    monitor = PlaybackMonitor([QueueItem("a", 1000), QueueItem("a", 1000)], HOUR, 0)
    now = 0
    for _ in range(2):
        for position in range(0, 1000, 10):
            now += 10
            assert monitor.observe(PlaybackState("playing", "a", None, position, 1000), now) is None
    verdicts = [monitor.observe(PlaybackState("idle"), now + wait) for wait in (10, 20, 30, 40)]
    assert verdicts[:3] == [None] * 3 and verdicts[3].status == "completed"


def test_autoplay_after_the_last_item_is_stopped():
    player = Player(1000)
    player.play(0, 0, 1000)
    verdict = player.report("playing", "other", 0, 1000)
    assert (verdict.status, verdict.stop_player, verdict.sleep_tv) == ("completed", True, True)


def test_autoplay_after_a_short_idle_moment_is_stopped():
    player = Player(1000)
    player.play(0, 0, 1000)
    assert player.report("idle") is None
    assert player.report("playing", "other", 0, 1000).stop_player


def test_viewer_starting_something_else_keeps_the_tv_on():
    player = Player(1000, 1000)
    player.play(0, 0, 500)
    verdict, waited = player.hold("playing", 600, item="other", position=0, duration=HOUR)
    assert (verdict.status, verdict.sleep_tv, verdict.stop_player, waited) == ("stopped", False, False, 10)


def test_single_stray_report_does_not_end_the_run():
    player = Player(1000)
    player.play(0, 0, 500)
    assert player.report("playing", "other", 0, 1000) is None
    player.play(0, 500, 600)


def test_foreign_item_long_after_the_end_belongs_to_the_viewer():
    player = Player(1000)
    player.play(0, 0, 990)
    assert player.hold("unknown", 130)[0] is None
    verdict, _ = player.hold("playing", 60, item="other", position=5, duration=HOUR)
    assert not verdict.sleep_tv


def test_unknown_never_counts_as_stopped():
    player = Player(2 * HOUR)
    player.play(0, 0, HOUR)
    verdict, waited = player.hold("unknown", 3 * HOUR)
    assert verdict.status == "completed"
    assert waited == pytest.approx(HOUR + 150, abs=20)


def test_unknown_from_the_start_uses_the_library_runtime():
    player = Player(1000, 500)
    assert player.hold("unknown", 3 * HOUR)[1] == pytest.approx(1650, abs=20)


def test_unknown_runtime_is_assumed_to_be_long():
    player = Player(None)
    assert not player.monitor.end_is_known
    assert player.hold("unknown", 5 * HOUR)[1] >= 3 * HOUR


def test_live_duration_replaces_a_missing_runtime():
    player = Player(None)
    player.report("playing", "i0", 100, 1000)
    assert player.monitor.end_is_known
    assert player.monitor.expected_end() == player.now + 900


def test_paused_before_losing_contact_gets_the_rest_of_its_allowance():
    player = Player(2 * HOUR, pause_limit=HOUR)
    player.play(0, 0, HOUR)
    player.hold("paused", 600, item="i0", position=HOUR, duration=2 * HOUR)
    waited = player.hold("unknown", 9 * HOUR)[1]
    assert waited == pytest.approx(HOUR + (HOUR - 600) + 150, abs=30)


def test_movie_that_ended_during_an_outage_is_finished():
    player = Player(HOUR)
    player.play(0, 0, HOUR // 2)
    assert player.hold("unknown", HOUR // 2)[0] is None
    verdict, waited = player.hold("idle", 600)
    assert (verdict.status, waited) == ("completed", 30)


def test_playlist_that_ended_during_an_outage_is_finished():
    player = Player(1000, 1000, 1000)
    player.play(0, 0, 500)
    assert player.hold("unknown", 2550)[0] is None
    assert player.hold("idle", 600)[0].status == "completed"


def test_time_without_contact_is_not_idle_time():
    player = Player(2 * HOUR)
    player.play(0, 0, HOUR)
    assert player.report("idle") is None
    assert player.hold("unknown", 600)[0] is None
    assert player.report("idle") is None  # Not ten minutes idle: nobody knows what happened
    assert player.hold("idle", 200)[0] is None


def test_alternating_unknown_reports_still_reach_a_decision():
    player = Player(1000)
    player.play(0, 0, 1000)
    for _ in range(5):
        verdict = player.report("idle") or player.report("unknown")
        if verdict:
            break
    assert verdict.status == "completed"


def test_player_that_never_reports_progress_ends_on_time():
    player = Player(1000)
    verdict, waited = player.hold("playing", 3 * HOUR, item="i0")
    assert verdict.status == "completed"
    assert waited == pytest.approx(1150, abs=20)


def test_player_without_item_ids_is_trusted():
    player = Player(1000)
    for position in range(0, 1000, 10):
        assert player.report("playing", None, position, 1000) is None
    assert player.hold("idle", 600)[0].status == "completed"


def test_item_ids_are_compared_loosely():
    monitor = PlaybackMonitor([QueueItem("ABCD-ef01", 1000)], HOUR, 0)
    for now in range(10, 60, 10):
        assert monitor.observe(PlaybackState("playing", "abcdef01", None, now, 1000), now) is None


def test_going_back_to_an_earlier_item():
    player = Player(1000, 1000, 1000)
    player.play(0, 0, 1000)
    player.play(1, 0, 300)
    player.play(0, 500, 1000)
    assert player.monitor.index == 0
    player.play(1, 0, 1000)
    player.play(2, 0, 1000)
    assert player.hold("idle", 600)[0].status == "completed"


def test_snapshot_survives_a_restart():
    player = Player(1000, 1000)
    player.play(0, 0, 1000)
    player.play(1, 0, 400)
    snapshot = player.monitor.snapshot(player.now, 5000)
    restored = PlaybackMonitor(player.monitor.items, HOUR, 77)
    restored.restore(snapshot, now=77, wall=5100)  # 100 seconds later, on another clock
    assert restored.index == 1
    assert restored.expected_end() == pytest.approx(77 + 1000 - 390 - 100, abs=15)
    assert not restored.is_long_over(77 + 1000)
    assert restored.is_long_over(77 + 2 * HOUR)


# --- Wall-clock time ---
def utc(*args):
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def test_next_occurrence():
    thursday = to_timestamp(datetime(2026, 1, 1, 21, 0), TZ)
    assert next_occurrence("20:30", None, TZ, thursday).isoformat() == "2026-01-02T20:30:00+02:00"
    assert next_occurrence("21:30", None, TZ, thursday).isoformat() == "2026-01-01T21:30:00+02:00"
    assert next_occurrence("20:30", "thu", TZ, thursday).isoformat() == "2026-01-08T20:30:00+02:00"
    assert next_occurrence("20:30", "wed,sat", TZ, thursday).isoformat() == "2026-01-03T20:30:00+02:00"
    exactly = to_timestamp(datetime(2026, 1, 1, 20, 30), TZ)
    assert next_occurrence("20:30", "thu", TZ, exactly).day == 8


def fire_times(time_of_day, start, count):
    trigger = RecurringTrigger(time_of_day, None, TZ, to_timestamp(start, TZ))
    return [trigger.next() for _ in range(count)]


def test_recurring_time_is_stable_across_clock_changes():
    times = fire_times("20:00", datetime(2026, 10, 24, 12, 0), 3)  # Clocks go back on the 25th
    assert [t.isoformat() for t in times] == [
        "2026-10-24T20:00:00+03:00", "2026-10-25T20:00:00+02:00", "2026-10-26T20:00:00+02:00",
    ]


def test_repeated_hour_fires_once():
    times = fire_times("01:30", datetime(2026, 10, 24, 12, 0), 3)
    assert [t.timestamp() for t in times] == [
        utc(2026, 10, 24, 22, 30), utc(2026, 10, 25, 23, 30), utc(2026, 10, 26, 23, 30),
    ]


@pytest.mark.parametrize("zone", ["Asia/Jerusalem", "Europe/London", "America/New_York", "Australia/Lord_Howe", "UTC"])
def test_triggers_always_move_forward(zone):
    """APScheduler asks for the next time in a tight loop, so standing still would freeze the app."""
    tz = ZoneInfo(zone)
    for time_of_day in ("00:00", "01:00", "01:30", "02:00", "02:30", "23:59"):
        trigger = RecurringTrigger(time_of_day, None, tz, utc(2026, 1, 1))
        times = [trigger.next().timestamp() for _ in range(400)]
        assert all(22 * HOUR <= b - a <= 26 * HOUR for a, b in zip(times, times[1:]))


def test_skipped_hour_still_fires_that_day():
    times = fire_times("02:30", datetime(2026, 3, 26, 12, 0), 2)  # 02:00-03:00 does not exist on the 27th
    assert times[0].isoformat() == "2026-03-27T03:30:00+03:00"
    assert times[1].isoformat() == "2026-03-28T02:30:00+03:00"


def test_local_conversion_ignores_the_fold():
    first, second = utc(2026, 10, 24, 22, 30), utc(2026, 10, 24, 23, 30)
    assert to_local(first, TZ) == to_local(second, TZ) == datetime(2026, 10, 25, 1, 30)
    assert to_local(second, TZ).fold == 0
    assert to_timestamp(to_local(second, TZ), TZ) == first
