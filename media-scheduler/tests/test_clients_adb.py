"""ADB client against a simulated TV: no adb binary, no network, no real sleeps."""
import asyncio
import sys
import time

import pytest

from app import adb_client
from app.adb_client import ADBClient, _find_foreground

ADDRESS = "10.9.8.7:5555"
LAUNCHER = "com.google.android.apps.tv.launcherx/.home.HomeActivity"
PLEX = "com.plexapp.android/com.plexapp.plex.home.tv.HomeActivityTV"
real_sleep = asyncio.sleep


class FakeTV:
    """Answers the adb commands the client sends, with the texts real adb prints."""

    def __init__(self):
        self.listed = None  # What `adb devices` shows
        self.connects = "device"  # "device" | "unauthorized" | "refused" | "timeout"
        self.screen = "Asleep"
        self.front = LAUNCHER
        self.home = LAUNCHER
        self.ignored_wakeups = 0
        self.ignores_sleep = self.ignores_power = False
        self.leaves_network_on_sleep = False
        self.launch_output = "Events injected: 1"
        self.log = []

    @property
    def keys(self):
        return [c[-1] for c in self.log if "keyevent" in c]

    def count(self, verb):
        return sum(c[0] == verb for c in self.log)

    async def run(self, *args, timeout=10):
        self.log.append(args)
        await real_sleep(0)
        if args[0] == "devices":
            rows = f"{ADDRESS}\t{self.listed}\n" if self.listed else ""
            return 0, f"List of devices attached\n{rows}", ""
        if args[0] == "disconnect":
            self.listed = None
            return 0, f"disconnected {ADDRESS}", ""
        if args[0] == "connect":
            if self.listed:
                return 0, f"already connected to {ADDRESS}", ""
            if self.connects == "timeout":
                return -1, "", "timeout"
            if self.connects == "refused":
                return 0, f"failed to connect to '{ADDRESS}': Connection refused", ""
            self.listed = self.connects
            if self.connects == "unauthorized":
                return 0, f"failed to authenticate to {ADDRESS}", ""
            return 0, f"connected to {ADDRESS}", ""
        assert args[:3] == ("-s", ADDRESS, "shell"), f"command without a fixed target: {args}"
        if self.listed != "device":
            return 1, "", f"error: device '{ADDRESS}' not found"
        if self.connects == "timeout":
            return -1, "", "timeout"
        return self.shell(*args[3:])

    def shell(self, *args):
        if args[0] == "echo":
            return 0, args[1], ""
        if args[:2] == ("dumpsys", "power"):
            return 0, f"POWER MANAGER\n  mWakefulness={self.screen}\n  mWakefulnessChanging=false", ""
        if args[:2] == ("dumpsys", "activity"):
            return 0, f"  mResumedActivity: ActivityRecord{{1a2b u0 {self.front} t7}}" if self.front else "", ""
        if args[:2] == ("dumpsys", "window"):
            return 0, "  mCurrentFocus=null", ""
        if args[0] == "cmd":
            return 0, f"priority=0 preferredOrder=0\n{self.home}", ""
        if args[0] in ("monkey", "am"):
            if "Events" in self.launch_output:
                self.front = PLEX if "plex" in " ".join(args) else "org.jellyfin.androidtv/.ui.MainActivity"
            return 0, self.launch_output, ""
        if args[0] == "input":
            self.press(args[2])
            return 0, "", ""
        raise AssertionError(f"unexpected command {args}")

    def press(self, key):
        if key in ("KEYCODE_WAKEUP", "KEYCODE_HOME") and self.screen != "Awake":
            if self.ignored_wakeups:
                self.ignored_wakeups -= 1
            else:
                self.screen = "Awake"
        if key == "KEYCODE_SLEEP" and not self.ignores_sleep:
            self.screen = "Asleep"
            if self.leaves_network_on_sleep:
                self.connects = "timeout"
        if key == "KEYCODE_POWER" and not self.ignores_power:
            self.screen = "Asleep" if self.screen in ("Awake", "Dreaming") else "Awake"


@pytest.fixture(autouse=True)
def no_sleeps(monkeypatch):
    slept = []

    async def sleep(seconds, *args):
        slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return slept


@pytest.fixture
def tv(monkeypatch):
    fake = FakeTV()
    monkeypatch.setattr(ADBClient, "_run_adb", lambda self, *args, **kw: fake.run(*args, **kw))
    return fake


@pytest.fixture
def client(tv):
    return ADBClient("10.9.8.7", 5555, "plex")


# --- Connection -------------------------------------------------------------

async def test_prepare_wakes_a_sleeping_tv_and_reports_steps(tv, client):
    steps = []

    async def on_step(name):
        steps.append(name)

    result = await client.prepare(on_step)
    assert (result.ok, result.state, result.was_awake, result.app_launched) == (True, "device", False, True)
    assert result.message == "" and client.last_error == ""
    assert steps == ["connecting", "waking", "launching"]
    assert tv.keys == ["KEYCODE_WAKEUP"]


async def test_stale_offline_entry_is_repaired(tv, client):
    tv.listed = "offline"
    assert (await client.prepare()).ok
    verbs = [c[0] for c in tv.log]
    assert verbs.index("disconnect") < verbs.index("connect")


async def test_listed_device_that_does_not_answer_is_not_trusted(tv, client):
    tv.listed, tv.connects = "device", "timeout"
    status = await client.get_detailed_status()
    assert (status["state"], status["is_ready"]) == ("offline", False)
    assert tv.count("disconnect") == 1


@pytest.mark.parametrize("connects, state, words", [
    ("timeout", "offline", "IP address has changed"),
    ("refused", "cannot_connect", "Network debugging"),
    ("unauthorized", "unauthorized", "Allow USB debugging?"),
])
async def test_connection_failures_are_distinguished(tv, client, connects, state, words):
    tv.connects = connects
    result = await client.prepare()
    assert (result.ok, result.state, result.was_awake, result.app_launched) == (False, state, None, False)
    assert words in result.message and client.last_error == result.message
    status = await client.get_detailed_status()
    assert status["state"] == state and words in status["message"]
    assert tv.keys == []


async def test_retries_are_bounded(tv, client):
    tv.connects = "timeout"
    await client.prepare()
    assert tv.count("connect") == 3


async def test_unauthorized_does_not_prompt_again_unless_asked(tv, client):
    tv.connects = "unauthorized"
    await client.prepare()
    await client.prepare()
    await client.get_detailed_status()
    assert tv.count("connect") == 1
    result = await client.connect()
    assert tv.count("connect") == 2
    assert (result["success"], result["state"]) == (False, "unauthorized")


async def test_unauthorized_tv_that_adb_drops_is_prompted_once(tv, client):
    async def run(*args, timeout=10):
        result = await FakeTV.run(tv, *args)
        if tv.listed == "unauthorized":
            tv.listed = None
        return result

    tv.connects, tv.run = "unauthorized", run
    assert (await client.prepare()).state == "unauthorized"
    assert tv.count("connect") == 1


async def test_connect_result_has_every_response_field(tv, client):
    result = await client.connect()
    assert result["success"] and result["raw_output"] == f"connected to {ADDRESS}"
    unset = await ADBClient("", 5555, "plex").connect()
    for status in (result, unset):
        assert {"configured_ip", "configured_port", "state", "is_ready", "message"} <= set(status)
    assert unset["state"] == "not_configured" and unset["message"]


async def test_missing_adb_binary_is_named(monkeypatch):
    monkeypatch.setattr(adb_client, "_get_adb_binary", lambda: "no-such-adb-binary")
    result = await ADBClient("10.9.8.7", 5555, "plex").prepare()
    assert not result.ok and "not installed" in result.message


@pytest.mark.parametrize("ip, port", [
    ("-s", 5555), ("--help", 5555), ("10.9.8.7 shell", 5555), ("10.9.8.7;reboot", 5555), ("10.9.8.7:5555", 5555),
    ("192.168.1", 5555), ("10.9.8.999", 5555), ("$(id)", 5555), ("10.9.8.7", 0), ("10.9.8.7", 70000), ("", 5555),
])
async def test_unsafe_addresses_never_reach_adb(tv, ip, port):
    client = ADBClient(ip, port, "plex")
    result = await client.prepare()
    assert not result.ok and result.state == "not_configured" and result.message
    assert not await client.turn_off_tv() and client.last_error
    assert await client.is_screen_on() is None
    assert await client.other_app_in_use() is None
    if ip and port:  # As typed into the Connect form
        assert (await ADBClient("", 5555, "plex").connect(ip, port))["state"] == "not_configured"
    assert tv.log == []


async def test_status_time_is_bounded_when_adb_hangs(monkeypatch, client):
    monkeypatch.setattr(asyncio, "sleep", real_sleep)

    async def hang(self, *args, timeout=10):
        await real_sleep(60)

    monkeypatch.setattr(ADBClient, "_run_adb", hang)
    started = time.monotonic()
    status = await client.get_detailed_status()
    assert time.monotonic() - started < 5
    assert status["state"] == "offline" and status["message"]


# --- Screen -----------------------------------------------------------------

@pytest.mark.parametrize("screen, expected", [
    ("Awake", True), ("Dreaming", True), ("Asleep", False), ("Dozing", False), ("garbage", None),
])
async def test_screen_states(tv, client, screen, expected):
    tv.screen = screen
    assert await client.is_screen_on() is expected


async def test_screen_state_is_unknown_when_adb_fails(tv, client):
    tv.connects = "timeout"
    assert await client.is_screen_on() is None


async def test_prepare_leaves_an_awake_screen_alone(tv, client):
    tv.screen = "Awake"
    result = await client.prepare()
    assert result.ok and result.was_awake is True
    assert tv.keys == []


async def test_prepare_ends_the_screensaver(tv, client):
    tv.screen = "Dreaming"
    result = await client.prepare()
    assert result.ok and result.was_awake is True
    assert tv.keys == ["KEYCODE_WAKEUP"] and tv.screen == "Awake"


async def test_wake_retries_and_uses_home_only_while_confirmed_off(tv, client):
    tv.ignored_wakeups = 2
    assert await client.wake()
    assert tv.keys == ["KEYCODE_WAKEUP", "KEYCODE_WAKEUP", "KEYCODE_HOME"]
    assert not any("monkey" in c for c in tv.log)


async def test_prepare_fails_when_the_screen_stays_off(tv, client):
    tv.ignored_wakeups = 99
    result = await client.prepare()
    assert not result.ok and "screen did not turn on" in result.message
    assert result.was_awake is False and not result.app_launched
    assert "KEYCODE_POWER" not in tv.keys


async def test_prepare_with_unreadable_screen_state_still_opens_the_app(tv, client):
    tv.screen = "garbage"
    tv.press = lambda key: None
    result = await client.prepare()
    assert (result.ok, result.was_awake, result.app_launched) == (False, None, True)
    assert result.message
    assert set(tv.keys) == {"KEYCODE_WAKEUP"}  # HOME would interrupt a viewer


# --- Sleep ------------------------------------------------------------------

async def test_sleep_uses_only_the_sleep_key(tv, client):
    tv.screen = "Awake"
    assert await client.turn_off_tv()
    assert tv.keys == ["KEYCODE_SLEEP"] and tv.screen == "Asleep"


async def test_sleep_sends_nothing_to_a_sleeping_tv(tv, client):
    assert await client.turn_off_tv()
    assert tv.keys == []


async def test_power_key_only_when_confirmed_still_on(tv, client):
    tv.screen, tv.ignores_sleep = "Awake", True
    assert await client.turn_off_tv()
    assert tv.keys == ["KEYCODE_SLEEP", "KEYCODE_POWER"] and tv.screen == "Asleep"


async def test_failed_sleep_is_reported(tv, client):
    tv.screen, tv.ignores_sleep, tv.ignores_power = "Awake", True, True
    assert not await client.turn_off_tv()
    assert "still on" in client.last_error
    assert tv.keys.count("KEYCODE_POWER") == 1


async def test_unknown_state_never_gets_the_power_toggle(tv, client):
    tv.screen, tv.ignores_sleep = "garbage", True
    assert not await client.turn_off_tv()
    assert tv.keys == ["KEYCODE_SLEEP"]
    assert "did not confirm" in client.last_error


async def test_tv_that_leaves_the_network_on_sleep_counts_as_asleep(tv, client):
    tv.screen, tv.leaves_network_on_sleep = "Awake", True
    assert await client.turn_off_tv()
    assert tv.keys == ["KEYCODE_SLEEP"]


async def test_connection_lost_before_the_sleep_command_is_not_success(tv, client):
    def drop(key):
        tv.connects = "timeout"
        raise ConnectionError

    async def run(*args, timeout=10):
        try:
            return await FakeTV.run(tv, *args)
        except ConnectionError:
            return 1, "", "error: closed"

    tv.screen, tv.press, tv.run = "Awake", drop, run
    assert not await client.turn_off_tv()
    assert "did not confirm" in client.last_error


async def test_unreachable_tv_is_not_reported_as_turned_off(tv, client):
    tv.connects = "timeout"
    assert not await client.turn_off_tv()
    assert "No answer" in client.last_error


# --- Apps -------------------------------------------------------------------

@pytest.mark.parametrize("output", [
    "** No activities found to run, monkey aborted.",
    "Error: Activity class {com.plexapp.android/.SplashActivity} does not exist.",
    "java.lang.SecurityException: not allowed",
])
async def test_launch_errors_printed_with_exit_code_zero(tv, client, output):
    tv.launch_output = output
    assert not await client.launch_app()
    assert "Could not open Plex" in client.last_error
    assert {c[3] for c in tv.log if len(c) > 3} >= {"monkey", "am"}


async def test_already_running_app_is_a_success(tv, client):
    tv.front, tv.launch_output = PLEX, "Warning: Activity not started, its current task has been brought to the front"
    assert await client.launch_app()


async def test_launch_that_never_reaches_the_foreground_fails(tv, client):
    tv.screen = "Awake"
    tv.launch_output = "injected"
    tv.front = "com.netflix.ninja/.MainActivity"
    result = await client.prepare()
    assert not result.ok and not result.app_launched and "com.netflix.ninja" in result.message


async def test_launch_is_accepted_when_the_foreground_is_not_reported(tv, client):
    tv.launch_output, tv.front = "injected", ""
    assert await client.launch_app()


async def test_launch_opens_the_requested_app(tv, client):
    assert await client.launch_app("jellyfin")
    assert tv.front.startswith("org.jellyfin.androidtv/")


async def test_stop_media(tv, client):
    assert await client.stop_media()
    assert tv.keys == ["KEYCODE_MEDIA_STOP"]


@pytest.mark.parametrize("screen, front, expected", [
    ("Awake", "com.google.android.youtube.tv/.MainActivity", True),
    ("Awake", PLEX, False),
    ("Awake", LAUNCHER, False),
    ("Awake", "com.google.android.tvlauncher/.MainActivity", False),
    ("Awake", "com.vendor.screens/.DreamActivity", False),
    ("Awake", "com.vendor.home/.Main", False),
    ("Awake", "", None),
    ("Dreaming", "com.google.android.youtube.tv/.MainActivity", False),
    ("Asleep", "com.google.android.youtube.tv/.MainActivity", False),
    ("garbage", PLEX, None),
])
async def test_other_app_in_use(tv, client, screen, front, expected):
    tv.screen, tv.front, tv.home = screen, front, "com.vendor.home/.Main"
    assert await client.other_app_in_use() is expected


async def test_other_app_in_use_is_unknown_when_unreachable(tv, client):
    tv.connects = "timeout"
    assert await client.other_app_in_use() is None


@pytest.mark.parametrize("dump, package", [
    # Android 7
    ("  mFocusedActivity: ActivityRecord{d0 u0 com.a.b/.Main t5}", "com.a.b"),
    # Android 9: one line per stack, topmost first
    ("    mResumedActivity: ActivityRecord{d0 u0 com.a.b/com.x.Main t5}\n    mResumedActivity: null", "com.a.b"),
    # Android 12+: the top activity wins over others that are resumed as well
    ("  ResumedActivity: ActivityRecord{1 u0 com.pip/.Pip t1}\n"
     "  topResumedActivity=ActivityRecord{2 u0 com.a.b/.Main} t9}", "com.a.b"),
    # Windows
    ("  mCurrentFocus=Window{9f u0 com.a.b/com.a.b.Main}\n  mFocusedApp=null", "com.a.b"),
    ("  mCurrentFocus=Window{9f u0 NotificationShade}\n  mFocusedApp=ActivityRecord{2 u0 com.a.b/.Main t9}", "com.a.b"),
    ("  mFocusedApp=AppWindowToken{c token=Token{4 ActivityRecord{5 u0 com.a.b/.Main t2}}}", "com.a.b"),
])
def test_foreground_formats(dump, package):
    assert _find_foreground(dump)[0] == package


def test_foreground_without_information():
    assert _find_foreground("  mResumedActivity: null\n  mCurrentFocus=null\nmLastPausedActivity: X{1 u0 a.b/.C}") is None


# --- Processes and locking --------------------------------------------------

async def test_commands_for_one_tv_do_not_overlap(monkeypatch):
    running = {}
    worst = {}

    async def run(self, *args, timeout=10):
        key = self.tv_address
        running[key] = running.get(key, 0) + 1
        worst[key] = max(worst.get(key, 0), running[key])
        both_busy.append(len([v for v in running.values() if v]) == 2)
        await real_sleep(0.005)
        running[key] -= 1
        return 0, "mWakefulness=Awake", ""

    both_busy = []
    monkeypatch.setattr(ADBClient, "_run_adb", run)
    clients = [ADBClient(f"10.0.0.{1 + i % 2}", 5555, "plex") for i in range(8)]
    await asyncio.gather(*(c._shell("dumpsys", "power") for c in clients))
    assert set(worst.values()) == {1}
    assert any(both_busy)  # Different TVs do not wait for each other


def test_lock_works_across_event_loops(monkeypatch):
    async def run(self, *args, timeout=10):
        await real_sleep(0.001)
        return 0, "ok", ""

    monkeypatch.setattr(ADBClient, "_run_adb", run)

    async def contend():
        client = ADBClient("10.0.0.1", 5555, "plex")
        return await asyncio.gather(*(client._shell("echo") for _ in range(3)))

    for _ in range(2):
        assert asyncio.run(contend()) == ["ok"] * 3


@pytest.fixture
def children(monkeypatch):
    """Lets _run_adb start real child processes and collects them."""
    started = []
    create = asyncio.create_subprocess_exec

    async def record(*args, **kwargs):
        started.append(await create(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    monkeypatch.setattr(adb_client, "_get_adb_binary", lambda: sys.executable)
    return started


async def test_timed_out_process_is_killed_and_reaped(children):
    client = ADBClient("10.0.0.1", 5555, "plex")
    result = await client._run_adb("-c", "import time; time.sleep(60)", timeout=0.3)
    assert result == (-1, "", "timeout")
    assert children[0].returncode is not None


async def test_cancelled_process_is_killed_and_lock_released(children):
    client = ADBClient("10.0.0.1", 5555, "plex")

    async def locked():
        async with adb_client._device_lock(client.tv_address):
            await client._run_adb("-c", "import time; time.sleep(60)", timeout=60)

    task = asyncio.create_task(locked())
    while not children:
        await real_sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert children[0].returncode is not None
    assert not adb_client._device_lock(client.tv_address).locked()


async def test_process_output_and_exit_code(children):
    client = ADBClient("10.0.0.1", 5555, "plex")
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    assert await client._run_adb("-c", code) == (3, "out", "err")
