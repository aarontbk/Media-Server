"""
Abstract interface for TV controllers (Android TV via ADB, Samsung Tizen) and the data
types they share with the scheduler.
"""
from __future__ import annotations

import ipaddress
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

# Receives a stage name ("connecting" | "waking" | "launching") as preparation advances.
StepCallback = Callable[[str], Awaitable[None]]

_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def is_valid_host(host: str) -> bool:
    """
    True for an IPv4 address or a host name. Rules out anything a command line or URL could
    read as something else, and short forms such as "192.168.1", which resolvers silently
    expand to a different device.
    """
    if not _HOSTNAME.fullmatch(host or ""):
        return False
    if re.fullmatch(r"[\d.]+", host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    return True


@dataclass(slots=True)
class TVPrepResult:
    """Outcome of getting the TV ready for playback."""

    ok: bool  # Reachable, screen on, and app launch accepted
    message: str = ""  # User-facing explanation, always set when ok is False
    state: str = "unknown"  # Same vocabulary as get_detailed_status()["state"]
    was_awake: bool | None = None  # Screen state before we touched it; None if unknown
    app_launched: bool = False


class BaseTVController(ABC):
    """Abstract interface for a TV controller."""

    # Why the most recent command failed, in user-facing words. Empty after a success.
    last_error: str = ""

    @abstractmethod
    async def is_screen_on(self) -> bool | None:
        """True/False if the TV answered, None if its state could not be determined."""

    @abstractmethod
    async def prepare(self, on_step: StepCallback | None = None) -> TVPrepResult:
        """Connect, wake the screen, verify it is on, and launch the media app."""

    @abstractmethod
    async def wake(self) -> bool:
        """Turn the screen on and verify it. Does not launch an app."""

    @abstractmethod
    async def launch_app(self, app: str | None = None) -> bool:
        """Launch the configured media app."""

    @abstractmethod
    async def stop_media(self) -> bool:
        """Stop whatever is playing using a remote-control style key press."""

    @abstractmethod
    async def turn_off_tv(self) -> bool:
        """
        Put the TV in standby. Must be safe to call when the TV is already off: it may
        never use a power *toggle* unless the screen is confirmed on.
        """

    @abstractmethod
    async def other_app_in_use(self) -> bool | None:
        """
        True if the viewer has switched to some other app (not the media app, launcher or
        screensaver); False if not; None if this TV cannot tell.
        """

    @abstractmethod
    async def get_detailed_status(self, **kwargs) -> dict:
        """
        Return a status dict with at minimum:
            state: str       — e.g. "device", "on", "standby", "offline", "not_configured"
            is_ready: bool   — True if the TV is reachable and controllable
            message: str     — Human-friendly status description
        """

    async def ensure_awake_and_ready(self) -> bool:
        """Compatibility wrapper around prepare()."""
        return (await self.prepare()).ok
