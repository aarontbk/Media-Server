"""Samsung controller against a simulated Tizen TV (REST through MockTransport, fake WebSocket)."""
import asyncio
import functools
import json
import logging

import httpx
import pytest
import websockets

from app.provider_factory import get_tv_controller
from app.samsung_tv import SamsungTVClient

TV = "10.0.0.70"
TOKEN = "12345678"


class FakeTizen:
    def __init__(self):
        self.power = "on"  # "on" | "standby" | "" (not reported) | None (off the network)
        self.pairing = "ms.channel.connect"
        self.key_works = self.wol_works = True
        self.has_app = True
        self.visible = True
        self.standby_polls_after_wol = 0
        self.keys, self.packets, self.urls, self.launches = [], [], [], 0

    def rest(self, request):
        assert request.url.host == TV and request.url.port == 8001
        if self.power is None:
            raise httpx.ConnectTimeout("off")
        if request.url.path == "/api/v2":
            power = self.power
            if power == "waking":
                self.standby_polls_after_wol -= 1
                self.power = "on" if self.standby_polls_after_wol <= 0 else "waking"
                power = "standby"
            device = {"name": "[TV] Living Room", "modelName": "QE55", **({"PowerState": power} if power else {})}
            return httpx.Response(200, json={"device": device})
        assert request.url.path == "/api/v2/applications/3201512006785"
        if not self.has_app:
            return httpx.Response(404, json={"code": 404})
        if request.method == "POST":
            self.launches += 1
            return httpx.Response(200)
        return httpx.Response(200, json={"running": True, "visible": self.visible})

    def connect(self, url, **kwargs):
        self.urls.append(url)
        if self.power is None:
            raise OSError(f"cannot connect to {url}")  # Worst case: the error text holds the token
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def recv(self):
        return json.dumps({"event": self.pairing, "data": {"token": "new-token"}})

    async def send(self, payload):
        key = json.loads(payload)["params"]["DataOfCmd"]
        self.keys.append(key)
        if key == "KEY_POWER" and self.key_works:
            self.power = "standby" if self.power == "on" else "on"

    def wol(self, client):
        self.packets.append(client.tv_mac)
        if self.wol_works:
            self.power = "waking" if self.standby_polls_after_wol else "on"
        return True


@pytest.fixture
def tv(monkeypatch):
    fake = FakeTizen()
    real_sleep = asyncio.sleep
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(fake.rest))
    )
    monkeypatch.setattr(websockets, "connect", fake.connect)
    monkeypatch.setattr(SamsungTVClient, "_send_wol_packet", lambda self: bool(self.tv_mac) and fake.wol(self))
    monkeypatch.setattr(asyncio, "sleep", lambda *_: real_sleep(0))
    return fake


@pytest.fixture
def client(tv):
    return SamsungTVClient(TV, "aa:bb:cc:dd:ee:ff", app_name="plex", token=TOKEN)


@pytest.mark.parametrize("power, screen, state", [
    ("on", True, "on"), ("standby", False, "standby"), ("", None, "on"), (None, None, "offline"),
])
async def test_power_states(tv, client, power, screen, state):
    tv.power = power
    assert await client.is_screen_on() is screen
    status = await client.get_detailed_status()
    assert status["state"] == state and status["message"] and status["is_ready"] is (power is not None)
    assert {"configured_ip", "configured_mac", "token"} <= set(status)


async def test_sleep_presses_power_once_when_on(tv, client):
    assert await client.turn_off_tv()
    assert tv.keys == ["KEY_POWER"] and tv.power == "standby"


@pytest.mark.parametrize("power, result", [("standby", True), ("", False), (None, False)])
async def test_sleep_never_toggles_without_confirmation(tv, client, power, result):
    tv.power = power
    assert await client.turn_off_tv() is result
    assert tv.keys == [] and bool(client.last_error) is not result


async def test_sleep_that_has_no_effect_is_reported(tv, client):
    tv.key_works = False
    assert not await client.turn_off_tv()
    assert tv.keys == ["KEY_POWER"] and "still reports" in client.last_error


async def test_wake_from_standby_uses_the_key_alone(tv, client):
    tv.power = "standby"
    assert await client.wake()
    assert tv.keys == ["KEY_POWER"] and tv.packets == []


async def test_wake_when_already_on_sends_nothing(tv, client):
    assert await client.wake()
    assert tv.keys == [] and tv.packets == []


async def test_wake_from_off_uses_wake_on_lan_and_does_not_toggle_it_back(tv, client):
    tv.power, tv.standby_polls_after_wol = None, 2
    assert await client.wake()
    assert len(tv.packets) == 1 and tv.keys == [] and tv.power == "on"


async def test_wake_falls_back_to_wake_on_lan(tv, client):
    tv.power, tv.key_works = "standby", False
    assert await client.wake()
    assert tv.keys == ["KEY_POWER"] and tv.packets


async def test_wake_failure_is_reported(tv, client):
    tv.power, tv.wol_works = None, False
    result = await client.prepare()
    assert not result.ok and result.message and result.was_awake is None and tv.launches == 0
    no_mac = SamsungTVClient(TV, "", app_name="plex")
    assert not await no_mac.wake() and "MAC" in no_mac.last_error


async def test_prepare(tv, client):
    steps = []

    async def on_step(name):
        steps.append(name)

    tv.power = "standby"
    result = await client.prepare(on_step)
    assert (result.ok, result.state, result.was_awake, result.app_launched) == (True, "on", False, True)
    assert steps == ["connecting", "waking", "launching"]


async def test_prepare_reports_a_missing_app_and_an_invisible_one(tv, client):
    tv.visible = False
    result = await client.prepare()
    assert not result.ok and "did not appear" in result.message
    tv.has_app = False
    result = await client.prepare()
    assert not result.ok and "not installed" in result.message and result.was_awake is True


@pytest.mark.parametrize("ip", ["", "10.0.0.70/x?y", "-x", "10.0.0"])
async def test_bad_address(tv, ip):
    client = SamsungTVClient(ip, "", token=TOKEN)
    result = await client.prepare()
    assert not result.ok and result.state == "not_configured" and result.message
    assert not await client.send_key("KEY_POWER") and not await client.turn_off_tv() and not await client.launch_app()
    assert await client.is_screen_on() is None and await client.other_app_in_use() is None
    assert (await client.get_detailed_status())["state"] == "not_configured"


async def test_launch_app_accepts_an_id_but_not_a_path(tv, client):
    assert await client.launch_app("3201512006785")
    assert not await client.launch_app("../../other")
    assert "not a valid" in client.last_error


async def test_pairing_token_is_exposed_but_never_logged(tv, client, caplog):
    caplog.set_level(logging.DEBUG, logger="app")
    assert await client.send_key("KEY_MUTE")
    assert client.token == "new-token" and f"token={TOKEN}" in tv.urls[0]
    tv.power = None
    assert not await client.send_key("KEY_MUTE")
    assert "new-token" not in caplog.text and TOKEN not in caplog.text
    assert "new-token" not in client.last_error


async def test_refused_pairing_is_a_failure(tv, client):
    tv.pairing = "ms.channel.unauthorized"
    assert not await client.send_key("KEY_MUTE")
    assert tv.keys == [] and "did not allow" in client.last_error and client.token == TOKEN


async def test_stop_and_other_app(tv, client):
    assert await client.stop_media() and tv.keys == ["KEY_STOP"]
    assert await client.other_app_in_use() is False
    tv.visible = False
    assert await client.other_app_in_use() is None


def test_factory():
    tv = get_tv_controller({"tv_type": "samsung", "samsung_tv_ip": TV, "tv_ip": "10.0.0.1", "media_provider": "plex"})
    assert isinstance(tv, SamsungTVClient) and tv.tv_ip == TV and tv.app_id == "3201512006785"
    tv = get_tv_controller({"tv_type": "android", "samsung_tv_ip": TV, "tv_ip": "10.0.0.1", "adb_port": 5555})
    assert tv.tv_address == "10.0.0.1:5555" and tv.media_provider == "jellyfin"
