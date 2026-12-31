"""The scheduler with the real media and TV clients. Only HTTP and the adb program are simulated."""
import asyncio
import functools
import re
from types import SimpleNamespace

import httpx
import pytest

from app import adb_client, main, media_provider
from app import provider_factory
from app import scheduler as sched
from app.adb_client import ADBClient
from test_clients_adb import FakeTV as FakeAdb
from test_clients_jellyfin import A, B, MISSING, TICKS, FakeJellyfin, session
from test_clients_plex import PMS, TOKEN, TV, FakePlex, playing
from test_core_support import HOUR, client, until, world  # noqa: F401

RUNTIME = 7200


class Player:
    """Plays a queue as the clock advances. Plex and Jellyfin report what it is doing."""

    def __init__(self, clock, runtime):
        self.clock, self.runtime = clock, runtime
        self.queue, self.started = [], 0

    def play(self, queue):
        self.queue, self.started = list(queue), self.clock.mono

    def now(self):
        """(item, position), or None once everything has played."""
        index, position = divmod(self.clock.mono - self.started, self.runtime)
        return (self.queue[int(index)], int(position)) if index < len(self.queue) else None


class PlexServer(FakePlex):
    def tv(self, request):
        response = super().tv(request)
        if request.url.path.endswith("/playMedia"):
            queue_id = re.search(r"/playQueues/(\d+)", request.url.params["containerKey"])[1]
            self.player.play(self.queues[queue_id])
        elif request.url.path.endswith("/stop"):
            self.player.play([])
        return response

    def pms(self, request):
        now = self.player.now()
        self.sessions = [playing(key=now[0]) | {"viewOffset": now[1] * 1000}] if now else []
        return super().pms(request)


class JellyfinServer(FakeJellyfin):
    def handle(self, request):
        now = self.player.now()
        item = session("tv", item=now and now[0], position=now[1] if now else 0)
        if now:
            item["NowPlayingItem"]["RunTimeTicks"] = self.player.runtime * TICKS
        self.sessions = [item]
        response = super().handle(request)
        if request.url.path == "/Sessions/tv/Playing":
            self.player.play(request.url.params["itemIds"].split(","))
        elif request.url.path == "/Sessions/tv/Playing/Stop":
            self.player.play([])
        return response


@pytest.fixture
async def home(client, world, monkeypatch):
    """Settings and simulators for a house with both media servers and an Android TV."""
    for module in (sched, main):
        monkeypatch.setattr(module, "get_media_provider", provider_factory.get_media_provider)
        monkeypatch.setattr(module, "get_tv_controller", provider_factory.get_tv_controller)
    plex, jellyfin, adb = PlexServer(), JellyfinServer(), FakeAdb()
    plex.player, jellyfin.player = Player(world.clock, RUNTIME), Player(world.clock, 5400)

    def answer(request):
        return jellyfin.handle(request) if request.url.port == 8096 else plex.handle(request)

    monkeypatch.setattr(ADBClient, "_run_adb", lambda self, *args, **kw: adb.run(*args, **kw))
    real_sleep = asyncio.sleep
    hurried = SimpleNamespace(**{**vars(asyncio), "sleep": lambda _seconds: real_sleep(0)})
    monkeypatch.setattr(adb_client, "asyncio", hurried)
    monkeypatch.setattr(media_provider, "asyncio", hurried)
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(answer))
    )
    saved = await client.post("/api/settings", json={
        "media_provider": "plex", "plex_url": f"http://{PMS}:32400", "plex_token": TOKEN, "plex_player_ip": TV,
        "jellyfin_url": f"http://{PMS}:8096", "jellyfin_api_key": "key", "tv_ip": "10.9.8.7",
    })
    assert saved.status_code == 200
    return SimpleNamespace(plex=plex, jellyfin=jellyfin, adb=adb)


async def test_scheduled_plex_playlist(client, world, home):
    playlist = (await client.post("/api/playlists", json={"name": "Shabbat"})).json()
    for item in ("101", "999", "102"):
        await client.post(f"/api/playlists/{playlist['id']}/items", json={"jellyfin_item_id": item, "name": item})
    checked = (await client.get(f"/api/playlists/{playlist['id']}?check=true")).json()
    assert [item["available"] for item in checked["items"]] == [True, False, True]

    job = (await client.post("/api/schedule", json={
        "name": "Shabbat", "target_type": "playlist", "jellyfin_item_id": playlist["id"], "item_type": "Playlist",
        "scheduled_time": world.local(2).isoformat(),
    })).json()
    assert "1 of 3 items" in job["warning"] and job["runtime_minutes"] == 240
    begin = world.clock.mono
    await until(lambda: world.runs(status="completed"))
    assert 2 * RUNTIME <= world.clock.mono - begin <= 2 * RUNTIME + 90
    assert (home.adb.screen, home.adb.keys) == ("Asleep", ["KEYCODE_WAKEUP", "KEYCODE_SLEEP"])
    assert len(home.plex.sent("/player/playback/playMedia")) == 1
    run, = (await client.get("/api/history")).json()
    assert (run["trigger"], run["status"], run["attempts"], run["media_provider"]) == ("schedule", "completed", 1, "plex")
    assert "1 of 3 items" in run["message"]


async def test_jellyfin_job_while_plex_is_active(client, world, home):
    job = await world.add_job(media_provider="jellyfin", jellyfin_item_id=A)
    assert (await client.post(f"/api/schedule/{job.id}/run")).status_code == 202
    await world.finish()
    job = await world.job(job.id)
    assert (job.status, job.last_run_error, job.runtime_minutes) == ("completed", None, 90)
    assert home.adb.front.startswith("org.jellyfin") and home.adb.screen == "Asleep"
    assert not home.plex.sent("/player/playback/playMedia")


async def test_ids_of_the_other_library_are_reported_as_missing(client, world, home):
    for provider, item in (("plex", A), ("jellyfin", "101"), ("jellyfin", MISSING)):
        job = await world.add_job(media_provider=provider, jellyfin_item_id=item)
        await sched.start_run(job.id, "manual")
        await world.finish()
        assert "no longer in the" in (await world.job(job.id)).last_run_error
    assert home.adb.log == []
    assert (await client.get(f"/api/image/{B}")).status_code == 404


async def test_unreachable_tv_is_explained(client, world, home):
    home.adb.connects, home.plex.tv_answers = "timeout", False
    await client.post("/api/play-now", json={"item_ids": ["101"]})
    await world.finish()
    job, = (await client.get("/api/schedule")).json()
    assert (job["status"], job["attempts"]) == ("failed", 3)
    assert "IP address has changed" in job["error_message"]
    status = (await client.get("/api/tv/status")).json()
    assert (status["adb_reachable"], status["playback_state"]) == (False, "idle") and status["adb_message"]


async def test_stopping_reaches_the_player(client, world, home):
    gate, real_sleep = asyncio.Event(), world.clock.sleep

    async def sleep(seconds):
        if seconds == sched.POLL_INTERVAL:
            await gate.wait()
        await real_sleep(seconds)

    world.clock.sleep = sleep
    job_id = (await client.post("/api/play-now", json={"item_ids": ["101", "102"]})).json()["job_id"]
    await until(lambda: sched.active_run(job_id) and sched.active_run(job_id).stage == "playing")
    status = (await client.get("/api/tv/status")).json()
    assert (status["playback_state"], status["now_playing"], status["screen_on"]) == ("playing", "Item 101", True)
    stopped = await client.post(f"/api/schedule/{job_id}/stop", json={"sleep_tv": True})
    assert stopped.json()["status"] == "cancelled"
    assert home.plex.player.now() is None and home.adb.screen == "Asleep"
