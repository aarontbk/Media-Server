import asyncio
import logging
import os
import re
import sys
import shutil
import weakref
from app.config import get_settings, get_data_dir
from app.tv_controller import BaseTVController, StepCallback, TVPrepResult, is_valid_host

logger = logging.getLogger(__name__)

# Per media provider: label, package, and activities to try if the launcher intent fails.
_APPS = {
    "jellyfin": ("Jellyfin", "org.jellyfin.androidtv", ("org.jellyfin.androidtv/.ui.startup.StartupActivity",)),
    "plex": ("Plex", "com.plexapp.android", (
        "com.plexapp.android/com.plexapp.plex.activities.SplashActivity",
        "com.plexapp.android/.SplashActivity",
    )),
}

# Packages that mean nobody is using the TV for something else.
_IDLE_PACKAGES = {
    "com.google.android.apps.tv.launcherx",
    "com.google.android.tvlauncher",
    "com.google.android.leanbacklauncher",
    "com.google.android.apps.tv.dreamx",
    "com.google.android.backdrop",
    "com.android.dreams.basic",
    "com.android.systemui",
}

_SCREEN_ON = ("awake", "dreaming")

_WAKEFULNESS = re.compile(
    r"(?:mWakefulness(?:Raw)?|get(?:Global)?WakefulnessLocked\(\))\s*=\s*(Awake|Asleep|Dozing|Dreaming)", re.I
)

# "u0 com.example.app/.MainActivity" inside an ActivityRecord or Window dump. The labels
# differ between Android versions; the first pattern that matches is the most specific.
_COMPONENT = r"[^\n]*?\s([A-Za-z][\w.]*)/([\w.$]+)"
_FOREGROUND = [
    re.compile(label + _COMPONENT) for label in (
        r"\bm?[tT]opResumedActivity\s*[:=]",
        r"\bm?ResumedActivity\s*[:=]",
        r"\bmFocusedActivity\s*[:=]",
        r"\bmCurrentFocus\s*=",
        r"\bmFocusedApp\s*=",
    )
]

# `input`, `am` and `monkey` report many failures as text with exit code 0.
_COMMAND_FAILED = re.compile(
    r"^\s*error\b|exception|monkey aborted|no activities found|can't find service|not found", re.I | re.M
)

# Keyed by event loop because an asyncio.Lock cannot be shared between loops, and by
# address because clients are created per request.
_device_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)

def _device_lock(address: str) -> asyncio.Lock:
    """The lock that serialises adb commands for one TV."""
    locks = _device_locks.setdefault(asyncio.get_running_loop(), {})
    return locks.setdefault(address, asyncio.Lock())

def _make_address(ip: str, port: int | str | None) -> str:
    """Build "host:port", or raise ValueError with a user-facing reason."""
    if not ip:
        raise ValueError("No TV IP address configured. Enter your TV's local IP address above to begin.")
    if not is_valid_host(ip):
        raise ValueError(f"'{ip}' is not a valid TV address. Enter only the IP address, for example 192.168.1.50.")
    if not str(port).isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError(f"'{port}' is not a valid ADB port. The usual port is 5555.")
    return f"{ip}:{int(port)}"

def _find_foreground(dump: str) -> tuple[str, str] | None:
    """(package, activity) in front according to a dumpsys activity/window dump."""
    for pattern in _FOREGROUND:
        if match := pattern.search(dump):
            return match.group(1), match.group(2)
    return None

def _failure_line(output: str) -> str:
    """The line of a failed command's output that says what went wrong."""
    lines = [line.strip() for line in output.splitlines() if line.strip()] or ["no output"]
    return next((line for line in lines if _COMMAND_FAILED.search(line)), lines[-1])[:150]

def _get_adb_binary() -> str:
    """Find the ADB executable path (bundled in PyInstaller, local bin/, or system PATH)."""
    # 1. PyInstaller temporary extraction directory
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        for sub in ["bin", ""]:
            cand = os.path.join(sys._MEIPASS, sub, "adb.exe" if sys.platform == "win32" else "adb")
            if os.path.exists(cand):
                return cand

    # 2. Local project bin/ directory
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    local_bin = os.path.join(base_dir, "bin", "adb.exe" if sys.platform == "win32" else "adb")
    if os.path.exists(local_bin):
        return local_bin

    # 3. System PATH
    found = shutil.which("adb")
    if found:
        return found

    return "adb"

def _get_adb_env() -> dict:
    """Prepare ADB environment variables and persistent key storage."""
    adb_env = os.environ.copy()
    data_dir = get_data_dir()
    android_dir = os.path.join(data_dir, ".android")
    os.makedirs(android_dir, exist_ok=True)
    adb_env["HOME"] = data_dir
    adb_env["ADB_VENDOR_KEYS"] = os.path.join(android_dir, "adbkey")
    return adb_env

class ADBClient(BaseTVController):
    """ADB-over-network client for controlling Android TV with guided connection flow."""
    
    def __init__(self, tv_ip: str | None = None, adb_port: int | None = None, media_provider: str | None = None):
        settings = get_settings()
        self.tv_ip = (tv_ip if tv_ip is not None else settings.tv_ip).strip()
        self.adb_port = adb_port if adb_port is not None else settings.adb_port
        self.media_provider = (media_provider or settings.media_provider or "jellyfin").lower()
        self.tv_address = ""
        self._address_problem = ""
        try:
            self.tv_address = _make_address(self.tv_ip, self.adb_port)
        except ValueError as e:
            self._address_problem = str(e)
    
    # -------------------------------------------------------------------------
    # Running adb
    # -------------------------------------------------------------------------
    async def _run_adb(self, *args: str, timeout: float = 10) -> tuple[int, str, str]:
        """Run an ADB command and return (returncode, stdout, stderr)."""
        cmd = [_get_adb_binary(), *args]
        logger.debug(f"Running ADB: {' '.join(cmd)}")
        # On Windows hide console window for subprocess
        creationflags = getattr(asyncio.subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_get_adb_env(),
                creationflags=creationflags,
            )
        except FileNotFoundError:
            logger.error("ADB binary not found. Ensure 'adb' is installed or bundled in bin/.")
            return -1, "", "adb binary not found"
        except OSError as e:
            logger.error(f"Could not start ADB: {e}")
            return -1, "", str(e)

        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"ADB command timed out: {' '.join(cmd)}")
            return -1, "", "timeout"
        finally:
            # Reached with a live process on timeout and on cancellation
            if proc.returncode is None:
                await self._kill(proc)
        return (
            proc.returncode,
            stdout.decode("utf-8", errors="ignore").strip(),
            stderr.decode("utf-8", errors="ignore").strip(),
        )

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except asyncio.TimeoutError:
            logger.warning(f"ADB process {proc.pid} did not exit after being killed")

    async def _shell(self, *args: str, timeout: float = 10) -> str | None:
        """Run a shell command on the TV. Returns its output, or None if it did not run."""
        async with _device_lock(self.tv_address):
            rc, stdout, stderr = await self._run_adb("-s", self.tv_address, "shell", *args, timeout=timeout)
        if rc == 0:
            return f"{stdout}\n{stderr}".strip()
        reason = _failure_line(f"{stderr}\n{stdout}")
        logger.warning(f"ADB shell {' '.join(args)} failed on {self.tv_address}: {reason}")
        if rc == -1 or re.search(r"device|closed|connect", reason, re.I):
            self.last_error = f"The TV at {self.tv_address} stopped responding ({reason})."
        else:
            self.last_error = f"The TV rejected a command ({reason})."
        return None

    async def _command(self, *args: str, timeout: float = 10) -> bool:
        """Run a shell command that should print no errors."""
        output = await self._shell(*args, timeout=timeout)
        if output is None:
            return False
        if _COMMAND_FAILED.search(output):
            reason = _failure_line(output)
            logger.warning(f"ADB shell {' '.join(args)} reported: {reason}")
            self.last_error = f"The TV rejected a command ({reason})."
            return False
        return True

    async def _press(self, key: str) -> bool:
        return await self._command("input", "keyevent", key)

    # -------------------------------------------------------------------------
    # Connection
    # -------------------------------------------------------------------------
    async def _listed_state(self, address: str) -> str | None:
        """The state `adb devices` shows for the address, or None if it is not listed."""
        _, stdout, _ = await self._run_adb("devices")
        for line in stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == address:
                return parts[1]
        return None

    async def _open_connection(self, address: str, timeout: float = 6, ask_again: bool = False) -> tuple[str, str]:
        """
        Make one connection attempt, repairing a stale entry. Returns (state, adb output),
        where state is 'device' | 'unauthorized' | 'offline' | 'cannot_connect'.
        ask_again reconnects an unauthorized TV, which shows the permission dialog again.
        """
        async with _device_lock(address):
            state = await self._listed_state(address)
            if state == "device":
                # adb keeps listing a TV that has left the network, so make it answer.
                rc, stdout, _ = await self._run_adb("-s", address, "shell", "echo", "ready", timeout=2)
                if rc == 0 and "ready" in stdout:
                    return "device", ""
            if state == "unauthorized" and not ask_again:
                return "unauthorized", ""
            if state is not None:
                # `adb connect` only answers "already connected" while the old entry exists.
                logger.info(f"ADB entry for {address} is stale ({state}), reconnecting")
                await self._run_adb("disconnect", address, timeout=3)

            rc, stdout, stderr = await self._run_adb("connect", address, timeout=timeout)
            output = stdout or stderr
            state = await self._listed_state(address)
            if state in ("connecting", "authorizing", "offline"):
                await asyncio.sleep(1)
                state = await self._listed_state(address)

        lowered = output.lower()
        if state == "device":
            return "device", output
        if state == "unauthorized" or "authenticate" in lowered or "unauthorized" in lowered:
            return "unauthorized", output
        if "refused" in lowered or "binary not found" in lowered:
            return "cannot_connect", output
        return "offline", output

    @staticmethod
    def _describe(state: str, address: str, output: str = "") -> str:
        """User-facing explanation of a connection state."""
        if state == "device":
            return f"Connected & Authorized! The TV at {address} is ready to be woken and controlled automatically."
        if state == "unauthorized":
            return (
                "PROMPT ON TV SCREEN: Please check your TV screen right now! A dialog 'Allow USB debugging?' has "
                "appeared. Check 'Always allow from this computer' and select OK with your TV remote, then click "
                "'Verify Connection'."
            )
        if "binary not found" in output:
            return "ADB is not installed on the server, so the TV cannot be controlled."
        if state == "cannot_connect":
            return (
                f"The TV at {address} is on the network but refused the connection. Turn on 'Network debugging' "
                "(or 'USB debugging') in the TV's Developer options."
            )
        return (
            f"No answer from the TV at {address}. It is switched off or disconnected from the network, "
            "or its IP address has changed."
        )

    async def _ensure_connected(self, attempts: int = 1) -> str:
        """Connect, retrying a TV that is still coming up. Returns the state and sets last_error."""
        if not self.tv_address:
            self.last_error = self._address_problem
            return "not_configured"
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(2)
            state, output = await self._open_connection(self.tv_address)
            if state == "device":
                self.last_error = ""
                return state
            self.last_error = self._describe(state, self.tv_address, output)
            logger.warning(f"ADB connect attempt {attempt + 1}/{attempts} to {self.tv_address}: {state} {output}")
            if state == "unauthorized":
                break  # Every further attempt would put a new dialog on the TV
        return state

    async def get_detailed_status(self, target_ip: str | None = None, target_port: int | None = None) -> dict:
        """
        Check the connection and authorization status of the Android TV.
        Returns:
            state: 'device' | 'unauthorized' | 'offline' | 'cannot_connect' | 'not_configured'
            message: Human-friendly explanation with step-by-step guidance
            is_ready: Boolean whether TV is ready to receive commands
        """
        return await self._check_status(target_ip, target_port, connect_timeout=3, time_limit=4)

    async def connect(self, target_ip: str | None = None, target_port: int | None = None) -> dict:
        """Explicitly trigger an ADB connect attempt and return the new status."""
        status = await self._check_status(target_ip, target_port, connect_timeout=8, time_limit=15, ask_again=True)
        status["success"] = status["is_ready"]
        return status

    async def _check_status(
        self,
        target_ip: str | None,
        target_port: int | None,
        connect_timeout: float,
        time_limit: float,
        ask_again: bool = False,
    ) -> dict:
        ip = (target_ip or self.tv_ip).strip()
        port = target_port or self.adb_port
        output = ""
        try:
            address = _make_address(ip, port)
        except ValueError as e:
            state, message = "not_configured", str(e)
        else:
            try:
                # Covers waiting for another command on the same TV as well
                async with asyncio.timeout(time_limit):
                    state, output = await self._open_connection(address, connect_timeout, ask_again)
            except TimeoutError:
                state = "offline"
            message = self._describe(state, address, output)
        return {
            "configured_ip": ip,
            "configured_port": port,
            "state": state,
            "is_ready": state == "device",
            "message": message,
            "raw_output": output,
        }

    # -------------------------------------------------------------------------
    # Screen
    # -------------------------------------------------------------------------
    async def _wakefulness(self) -> str | None:
        """'awake' | 'asleep' | 'dozing' | 'dreaming', or None if the TV did not say."""
        match = _WAKEFULNESS.search(await self._shell("dumpsys", "power", timeout=5) or "")
        return match.group(1).lower() if match else None

    async def is_screen_on(self) -> bool | None:
        """True/False if the TV answered, None if its state could not be determined."""
        if await self._ensure_connected() != "device":
            return None
        state = await self._wakefulness()
        return None if state is None else state in _SCREEN_ON

    async def _wake_screen(self) -> str | None:
        """Press WAKEUP until the screen is confirmed on. Returns the last wakefulness seen."""
        state = await self._wakefulness()
        for attempt in range(4):
            if state == "awake":
                break
            if state is None and attempt:
                await self._ensure_connected()  # Waking can restart the TV's network
            await self._press("KEYCODE_WAKEUP")
            if attempt and state in ("asleep", "dozing"):
                # Some TVs ignore WAKEUP in deep standby. HOME wakes too, and is no toggle.
                await self._press("KEYCODE_HOME")
            await asyncio.sleep(1.5)
            state = await self._wakefulness()

        if state in _SCREEN_ON:
            self.last_error = ""
            return state
        if state is None:
            self.last_error = self.last_error or "The TV did not report whether its screen turned on."
        else:
            self.last_error = f"The TV at {self.tv_address} answered, but its screen did not turn on."
        logger.warning(self.last_error)
        return state

    async def wake(self) -> bool:
        """Turn the screen on and verify it. Does not launch an app."""
        return await self._ensure_connected(attempts=3) == "device" and await self._wake_screen() in _SCREEN_ON

    async def turn_off_tv(self) -> bool:
        """Put the TV to sleep and verify it. Does nothing if the screen is already off."""
        if await self._ensure_connected(attempts=2) != "device":
            return False
        before = await self._wakefulness()
        if before and before not in _SCREEN_ON:
            logger.info(f"TV at {self.tv_address} is already asleep")
            return True

        # KEYCODE_SLEEP is not a toggle, so it is safe even when the state is unknown
        sent = await self._press("KEYCODE_SLEEP")
        state = await self._wait_for_sleep()
        if state in _SCREEN_ON:
            key = "KEYCODE_POWER" if sent else "KEYCODE_SLEEP"
            logger.warning(f"TV screen is still on after KEYCODE_SLEEP, sending {key}")
            sent = await self._press(key)
            state = await self._wait_for_sleep()

        # A TV that was on, took the command and then left the network has gone to sleep
        if state in ("asleep", "dozing") or (state == "gone" and sent and before):
            logger.info(f"TV at {self.tv_address} is asleep ({state})")
            self.last_error = ""
            return True
        if state in _SCREEN_ON:
            self.last_error = f"The TV at {self.tv_address} was told to sleep, but its screen is still on."
        else:
            self.last_error = f"The TV at {self.tv_address} did not confirm that it went to sleep."
        logger.warning(self.last_error)
        return False

    async def _wait_for_sleep(self) -> str | None:
        """Poll until the screen is off. Returns the last wakefulness seen, or 'gone' if the TV left the network."""
        for _ in range(4):
            await asyncio.sleep(1.5)
            state = await self._wakefulness()
            if state in ("asleep", "dozing"):
                break
            if state is None and await self._ensure_connected() == "offline":
                return "gone"
        return state

    # -------------------------------------------------------------------------
    # Apps
    # -------------------------------------------------------------------------
    async def _foreground(self) -> tuple[str, str] | None:
        """(package, activity) in front, or None if the TV does not say."""
        for section in (("activity", "activities"), ("window",)):
            if found := _find_foreground(await self._shell("dumpsys", *section, timeout=5) or ""):
                return found
        return None

    async def _launch(self, app: str) -> bool:
        """Open the app and wait for it to reach the foreground."""
        label, package, activities = _APPS.get(app, _APPS["jellyfin"])
        launcher = ("monkey", "-p", package, "-c")
        commands = [
            (*launcher, "android.intent.category.LAUNCHER", "1"),
            (*launcher, "android.intent.category.LEANBACK_LAUNCHER", "1"),
            *(("am", "start", "-n", activity) for activity in activities),
        ]
        for command in commands:
            if await self._command(*command, timeout=15):
                break
            reason = self.last_error
            if await self._ensure_connected() != "device":
                return False
        else:
            self.last_error = f"Could not open {label} on the TV. {reason}"
            return False

        logger.info(f"{label} launch command accepted by {self.tv_address}")
        unanswered = 0
        for _ in range(8):
            front = await self._foreground()
            if front and front[0] == package:
                self.last_error = ""
                return True
            unanswered += front is None
            if unanswered == 3:
                logger.info(f"The TV does not report its foreground app; assuming {label} opened")
                self.last_error = ""
                return True
            await asyncio.sleep(1)
        in_front = front[0] if front else "another app"
        self.last_error = f"{label} was opened, but {in_front} is still in front on the TV."
        logger.warning(self.last_error)
        return False

    async def launch_app(self, app: str | None = None) -> bool:
        """Launch the media app matching the provider (jellyfin or plex)."""
        if await self._ensure_connected() != "device":
            return False
        return await self._launch((app or self.media_provider).lower())

    async def prepare(self, on_step: StepCallback | None = None) -> TVPrepResult:
        """Connect, wake the screen, verify it is on, and launch the media app."""
        async def step(stage: str) -> None:
            if on_step:
                await on_step(stage)

        await step("connecting")
        state = await self._ensure_connected(attempts=3)
        if state != "device":
            return TVPrepResult(ok=False, message=self.last_error, state=state)

        before = await self._wakefulness()
        was_awake = None if before is None else before in _SCREEN_ON
        screen_problem = ""
        if before != "awake":
            await step("waking")
            after = await self._wake_screen()
            if after not in _SCREEN_ON:
                screen_problem = self.last_error
                if after:  # Confirmed off, so there is no point in opening an app
                    return TVPrepResult(ok=False, message=screen_problem, state=state, was_awake=was_awake)

        await step("launching")
        launched = await self._launch(self.media_provider)
        self.last_error = screen_problem or self.last_error
        return TVPrepResult(
            ok=launched and not screen_problem,
            message=self.last_error,
            state=state,
            was_awake=was_awake,
            app_launched=launched,
        )

    async def stop_media(self) -> bool:
        """Press the remote's Stop key."""
        return await self._ensure_connected() == "device" and await self._press("KEYCODE_MEDIA_STOP")

    async def other_app_in_use(self) -> bool | None:
        """True if the viewer switched to an app other than the media app, launcher or screensaver."""
        if await self._ensure_connected() != "device":
            return None
        state = await self._wakefulness()
        if state is None:
            return None
        if state != "awake":
            return False
        front = await self._foreground()
        if front is None:
            return None
        package, activity = front
        media_package = _APPS.get(self.media_provider, _APPS["jellyfin"])[1]
        if package == media_package or package in _IDLE_PACKAGES or "dream" in activity.lower():
            return False
        # Manufacturers ship their own launchers: ask which package is the home screen
        home = await self._shell(
            "cmd", "package", "resolve-activity", "--brief",
            "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME",
        )
        return not any(line.startswith(f"{package}/") for line in (home or "").splitlines())
