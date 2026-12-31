"""
Samsung Smart TV (Tizen OS) controller implementing BaseTVController.
Uses:
  - Wake-on-LAN for powering on from standby
  - Samsung SmartThings REST API (port 8001) for power state and app launch
  - Samsung Encrypted WebSocket API (port 8002) for remote key events
"""
import asyncio
import base64
import json
import logging
import re
import socket
import ssl
from urllib.parse import quote

import httpx
import websockets

from app.tv_controller import BaseTVController, StepCallback, TVPrepResult, is_valid_host

logger = logging.getLogger(__name__)

# Known Tizen app IDs
TIZEN_APP_IDS = {
    "jellyfin": "3201807016499",
    "plex": "3201512006785",
    "netflix": "11101200001",
    "youtube": "111299001912",
}


class SamsungTVClient(BaseTVController):
    """
    Samsung Smart TV (Tizen OS) controller.
    
    Capabilities:
    - Wake-on-LAN from standby using MAC address
    - Power state check via Samsung REST API
    - App launch via REST (port 8001)
    - Remote key events via WebSocket (port 8002)
    """

    def __init__(
        self,
        tv_ip: str = "",
        tv_mac: str = "",
        app_id: str = "",
        app_name: str = "jellyfin",
        token: str | None = None,
    ):
        self.tv_ip = tv_ip.strip()
        self.tv_mac = tv_mac.strip()
        # Allow either a raw app ID or a well-known name
        if app_id and app_id.strip():
            self.app_id = app_id.strip()
        else:
            self.app_id = TIZEN_APP_IDS.get(app_name.lower(), TIZEN_APP_IDS["jellyfin"])
        self.token = token  # Persisted WebSocket auth token (set after first pairing)
        self._address_problem = ""
        if not self.tv_ip:
            self._address_problem = "No Samsung TV IP address configured."
        elif not is_valid_host(self.tv_ip):
            self._address_problem = f"'{self.tv_ip}' is not a valid TV address."
        self._rest_base = f"http://{self.tv_ip}:8001/api/v2"
        self._ws_url = f"wss://{self.tv_ip}:8002/api/v2/channels/samsung.remote.control"

    # -------------------------------------------------------------------------
    # Power state
    # -------------------------------------------------------------------------
    async def _get_device(self) -> dict:
        """The TV's own description of itself. Raises httpx.HTTPError or ValueError."""
        async with httpx.AsyncClient(timeout=4) as client:
            resp = await client.get(self._rest_base)
        resp.raise_for_status()
        data = resp.json()
        device = data.get("device") if isinstance(data, dict) else None
        if not isinstance(device, dict):
            raise ValueError("unexpected response")
        return device

    async def is_screen_on(self) -> bool | None:
        """
        True/False from the TV's reported PowerState. None if the TV does not answer or is an
        older model that does not report it: guessing would make KEY_POWER do the opposite.
        """
        if self._address_problem:
            return None
        try:
            power = str((await self._get_device()).get("PowerState") or "").lower()
        except (httpx.HTTPError, ValueError) as e:
            logger.debug(f"Samsung REST check failed (TV may be fully off): {type(e).__name__}")
            return None
        return power == "on" if power else None

    async def get_detailed_status(self, **kwargs) -> dict:
        """Return detailed TV status dict."""
        status = {
            "state": "not_configured",
            "is_ready": False,
            "message": self._address_problem,
            "configured_ip": self.tv_ip,
            "configured_mac": self.tv_mac,
            "token": self.token,
        }
        if self._address_problem:
            return status
        try:
            device = await self._get_device()
        except httpx.HTTPStatusError as e:
            return {
                **status,
                "state": "error",
                "message": f"Samsung REST API returned HTTP {e.response.status_code}.",
            }
        except (httpx.HTTPError, ValueError) as e:
            return {
                **status,
                "state": "offline",
                "message": (
                    f"TV at {self.tv_ip} is unreachable. Make sure it is on the same network and has REST API "
                    f"enabled. ({type(e).__name__})"
                ),
            }
        power = str(device.get("PowerState") or "").lower()
        if power:
            state = "on" if power == "on" else "standby"
            message = f"Samsung TV at {self.tv_ip} is {'ON' if state == 'on' else 'in standby'}."
        else:
            state = "on"  # Models without PowerState only answer while they are running
            message = f"Samsung TV at {self.tv_ip} answers, but does not report whether its screen is on."
        return {
            **status,
            "state": state,
            "is_ready": True,
            "message": message,
            "device_name": device.get("name") or "Samsung Smart TV",
            "model": device.get("modelName") or "",
        }

    # -------------------------------------------------------------------------
    # Wake-on-LAN
    # -------------------------------------------------------------------------
    def _send_wol_packet(self) -> bool:
        """Send a Wake-on-LAN magic packet to the TV's MAC address."""
        if not self.tv_mac:
            logger.warning("Samsung WoL: No MAC address configured — cannot send magic packet")
            return False
        try:
            mac = self.tv_mac.replace(":", "").replace("-", "").replace(".", "")
            if len(mac) != 12:
                logger.error(f"Samsung WoL: Invalid MAC address format: {self.tv_mac}")
                return False
            mac_bytes = bytes.fromhex(mac)
            magic = b"\xff" * 6 + mac_bytes * 16
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.sendto(magic, ("255.255.255.255", 9))
            logger.info(f"Samsung WoL: Magic packet sent to {self.tv_mac}")
            return True
        except Exception as e:
            logger.error(f"Samsung WoL: Failed to send magic packet: {e}")
            return False

    # -------------------------------------------------------------------------
    # App launch via Samsung REST API
    # -------------------------------------------------------------------------
    async def launch_app(self, app: str | None = None) -> bool:
        """Launch a Tizen app by ID using Samsung REST API (POST /api/v2/applications/{id})."""
        target_id = app or self.app_id
        if self._address_problem:
            self.last_error = self._address_problem
            return False
        if not re.fullmatch(r"[\w.-]+", target_id):
            self.last_error = f"'{target_id}' is not a valid Samsung app ID."
            return False
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.post(f"{self._rest_base}/applications/{target_id}")
        except httpx.HTTPError as e:
            logger.error(f"Samsung: App launch failed: {type(e).__name__}")
            self.last_error = f"The Samsung TV at {self.tv_ip} did not answer the app launch command."
            return False
        if resp.status_code in (200, 201):
            logger.info(f"Samsung: App {target_id} launch command sent successfully")
            self.last_error = ""
            return True
        logger.warning(f"Samsung: App launch returned {resp.status_code}: {resp.text[:200]}")
        if resp.status_code == 404:
            self.last_error = f"App {target_id} is not installed on the Samsung TV."
        else:
            self.last_error = f"The Samsung TV refused to open the app (HTTP {resp.status_code})."
        return False

    async def _app_visible(self) -> bool | None:
        """Whether the media app is on screen, or None if the TV does not say."""
        try:
            async with httpx.AsyncClient(timeout=4) as client:
                resp = await client.get(f"{self._rest_base}/applications/{self.app_id}")
            visible = resp.json().get("visible") if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return None
        return visible if isinstance(visible, bool) else None

    # -------------------------------------------------------------------------
    # WebSocket remote key events
    # -------------------------------------------------------------------------
    async def send_key(self, key: str) -> bool:
        """Send a remote control key event via Samsung WebSocket API."""
        if self._address_problem:
            self.last_error = self._address_problem
            return False

        app_name_b64 = base64.b64encode(b"Media Scheduler").decode("utf-8")
        ws_url = self._ws_url + f"?name={quote(app_name_b64)}"
        if self.token:
            ws_url += f"&token={quote(self.token)}"

        payload = json.dumps({
            "method": "ms.remote.control",
            "params": {
                "Cmd": "Click",
                "DataOfCmd": key,
                "Option": "false",
                "TypeOfRemote": "SendRemoteKey"
            }
        })

        try:
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE

            async with websockets.connect(
                ws_url,
                ssl=ssl_ctx,
                open_timeout=5,
                close_timeout=2,
                ping_interval=None,
            ) as ws:
                # First message is the server's hello (may include token). While unpaired it
                # only arrives once the viewer has answered the dialog on the TV.
                hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=5 if self.token else 20))
                event = hello.get("event")
                if event != "ms.channel.connect":
                    logger.warning(f"Samsung: Remote control refused by the TV ({event})")
                    self.last_error = (
                        "The Samsung TV did not allow remote control. Accept 'Media Scheduler' on the TV screen, or "
                        "under Settings > General > External Device Manager > Device Connection Manager."
                    )
                    return False
                new_token = (hello.get("data") or {}).get("token")
                if new_token and new_token != self.token:
                    logger.info("Samsung: New WebSocket token received")
                    self.token = new_token

                await ws.send(payload)
        except (OSError, ValueError, AttributeError, asyncio.TimeoutError, websockets.WebSocketException) as e:
            # The exception text can contain the URL, and with it the pairing token
            logger.warning(f"Samsung: WebSocket key {key} failed: {type(e).__name__}")
            self.last_error = f"The Samsung TV at {self.tv_ip} did not accept a remote control connection."
            return False
        logger.info(f"Samsung: Key {key} sent via WebSocket")
        self.last_error = ""
        return True

    # -------------------------------------------------------------------------
    # BaseTVController implementation
    # -------------------------------------------------------------------------
    async def wake(self) -> bool:
        """
        Turn the TV on and verify it. KEY_POWER is a toggle, so it is pressed at most once and
        only while the TV reports standby; Wake-on-LAN covers a TV that is fully off.
        """
        if self._address_problem:
            self.last_error = self._address_problem
            return False
        self.last_error = ""
        state = await self.is_screen_on()
        if state is None and not self.tv_mac:
            self.last_error = (
                f"No answer from the Samsung TV at {self.tv_ip}, and no MAC address is configured to wake it."
            )
            return False
        pressed = packet_sent = False
        for poll in range(12):
            if state:
                break
            # After a magic packet, give the TV time to come up before touching a toggle
            if state is False and not pressed and (not packet_sent or poll >= 3):
                pressed = True
                await self.send_key("KEY_POWER")
            elif poll % 5 == 0 and (state is None or pressed):
                packet_sent = self._send_wol_packet() or packet_sent
            await asyncio.sleep(2.5)
            state = await self.is_screen_on()
        if state:
            self.last_error = ""
            return True
        if state is False:
            self.last_error = f"The Samsung TV at {self.tv_ip} is still in standby. {self.last_error}".strip()
        else:
            self.last_error = f"The Samsung TV at {self.tv_ip} did not turn on, or does not report its power state."
        logger.warning(self.last_error)
        return False

    async def prepare(self, on_step: StepCallback | None = None) -> TVPrepResult:
        """Wake the TV if needed, then launch the configured app and check that it is showing."""
        async def step(stage: str) -> None:
            if on_step:
                await on_step(stage)

        await step("connecting")
        if self._address_problem:
            self.last_error = self._address_problem
            return TVPrepResult(ok=False, message=self.last_error, state="not_configured")
        was_awake = await self.is_screen_on()
        status = await self.get_detailed_status()
        if status["state"] != "on":
            await step("waking")
            if not await self.wake():
                return TVPrepResult(ok=False, message=self.last_error, state=status["state"], was_awake=was_awake)

        await step("launching")
        launched = False
        for attempt in range(3):  # A TV that just booted refuses apps for a few seconds
            if attempt:
                await asyncio.sleep(3)
            launched = await self.launch_app()
            if launched:
                break
        if launched and not await self._wait_until_visible():
            launched = False
            self.last_error = "The app was opened, but it did not appear on the Samsung TV."
        return TVPrepResult(
            ok=launched, message=self.last_error, state="on", was_awake=was_awake, app_launched=launched
        )

    async def _wait_until_visible(self) -> bool:
        """Whether the media app shows up. A TV that cannot tell gets the benefit of the doubt."""
        for _ in range(8):
            if await self._app_visible() is not False:
                return True
            await asyncio.sleep(1)
        return False

    async def turn_off_tv(self) -> bool:
        """Put the TV in standby with KEY_POWER, only if it confirms that it is on."""
        if self._address_problem:
            self.last_error = self._address_problem
            return False
        state = await self.is_screen_on()
        if state is False:
            self.last_error = ""
            return True
        if state is None:
            self.last_error = (
                f"The Samsung TV at {self.tv_ip} did not say whether it is on, so the power key was not sent."
            )
            logger.warning(self.last_error)
            return False
        logger.info(f"Sending KEY_POWER (standby) to Samsung TV at {self.tv_ip}")
        if not await self.send_key("KEY_POWER"):
            return False
        for _ in range(6):
            await asyncio.sleep(1.5)
            if not await self.is_screen_on():  # Standby, or already off the network
                return True
        self.last_error = f"The Samsung TV at {self.tv_ip} still reports that it is on."
        logger.warning(self.last_error)
        return False

    async def stop_media(self) -> bool:
        """Press the remote's Stop key."""
        return await self.send_key("KEY_STOP")

    async def other_app_in_use(self) -> bool | None:
        """False while the media app is showing. Tizen does not say what else is on screen."""
        return False if not self._address_problem and await self._app_visible() else None
