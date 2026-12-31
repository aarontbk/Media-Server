"""Every endpoint of the API, over HTTP against the real app with a fake TV and media server."""
import asyncio
import time
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app import database, main
from app import scheduler as sched
from app.media_provider import NotFoundError, PlaybackError, PlaybackState, ProviderError
from app.models import PlaylistItem
from test_core_support import HOUR, MINUTE, client, in_future, running, until, world  # noqa: F401


def movie(**fields):
    body = {"name": "Movie night", "jellyfin_item_id": "m1", "scheduled_time": in_future()}
    return {**body, **fields}


def weekly(**fields):
    return movie(scheduled_time=None, schedule_type="weekly", days_of_week="fri", time_of_day="20:30", **fields)


async def create(client, **fields):
    response = await client.post("/api/schedule", json=movie(**fields))
    assert response.status_code == 201, response.text
    return response.json()


async def timer_ids():
    return {timer.id for timer in await sched.scheduler.get_schedules()}


def error(response, status):
    """The readable text of an error, which every 4xx and 5xx must have."""
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and detail
    return detail


# --- Creating schedules ---
async def test_create_one_time_job(client, world):
    job = await create(client, audio_language="heb", image_tag="t")
    assert (job["status"], job["enabled"], job["skip_next"], job["attempts"]) == ("pending", True, False, 0)
    assert job["runtime_minutes"] == 120 and job["warning"] is None
    assert job["media_provider"] == "jellyfin"
    assert job["scheduled_timestamp"] == job["next_run_timestamp"]
    assert job["scheduled_timestamp"] == pytest.approx(time.time() + HOUR, abs=5)
    assert datetime.fromisoformat(job["next_run_at"]).tzinfo is None
    assert abs(datetime.fromisoformat(job["created_at"]) - world.local()).total_seconds() < 10
    assert await timer_ids() == {f"playback_{job['id']}"}
    assert (await client.get("/api/schedule")).json() == [job]


async def test_aware_datetimes_are_converted(client):
    job = await create(client, scheduled_time=datetime.fromtimestamp(time.time() + 7200).astimezone().isoformat())
    assert job["scheduled_timestamp"] == pytest.approx(time.time() + 7200, abs=5)


async def test_create_recurring_job_normalises_input(client):
    response = await client.post(
        "/api/schedule", json=weekly() | {"days_of_week": "Sat, fri,FRI", "time_of_day": "8:05"}
    )
    job = response.json()
    assert (job["days_of_week"], job["time_of_day"]) == ("fri,sat", "08:05")
    assert datetime.fromisoformat(job["next_run_at"]).strftime("%a %H:%M") in ("Fri 08:05", "Sat 08:05")


@pytest.mark.parametrize("change, field, words", [
    ({"time_of_day": "25:00"}, "time_of_day", "24-hour"),
    ({"time_of_day": "8pm"}, "time_of_day", "24-hour"),
    ({"time_of_day": None}, None, "time of day"),
    ({"days_of_week": "fry"}, "days_of_week", "unknown day"),
    ({"days_of_week": ""}, None, "at least one day"),
    ({"schedule_type": "yearly"}, "schedule_type", "once"),
    ({"schedule_type": "once"}, None, "date and time"),
    ({"target_type": "folder"}, "target_type", "playlist"),
    ({"name": "  "}, "name", "at least 1"),
    ({"jellyfin_item_id": ""}, "jellyfin_item_id", "at least 1"),
])
async def test_invalid_schedules_are_rejected_readably(client, change, field, words):
    response = await client.post("/api/schedule", json=weekly() | change)
    assert words in error(response, 422)
    assert response.json()["errors"][0]["field"] == field
    assert (await client.get("/api/schedule")).json() == [] and await timer_ids() == set()


async def test_create_rejects_the_past_and_missing_playlists(client):
    assert "future" in error(await client.post("/api/schedule", json=movie(scheduled_time=in_future(-1))), 400)
    body = movie(target_type="playlist", jellyfin_item_id="nope")
    assert "does not exist" in error(await client.post("/api/schedule", json=body), 400)


async def test_create_warns_about_items_that_are_gone(client, world):
    assert "no longer in the Plex library" in (await create(client, jellyfin_item_id="gone"))["warning"]
    playlist = await world.add_playlist("m1", "gone")
    job = await create(client, target_type="playlist", jellyfin_item_id=playlist.id)
    assert "1 of 2 items" in job["warning"]
    world.provider.unreachable = 1
    assert (await create(client))["warning"] is None  # An unreachable server says nothing about the item


async def test_nothing_is_saved_without_a_scheduler(world, client):
    await sched.stop_scheduler()
    assert "not running" in error(await client.post("/api/schedule", json=movie()), 503)
    assert (await client.get("/api/schedule")).json() == []


# --- Editing ---
async def test_update_applies_only_what_is_sent(client):
    job = await create(client, audio_language="heb", subtitle_enabled=True, subtitle_language="eng")
    url = f"/api/schedule/{job['id']}"
    changed = (await client.put(url, json={"name": "Renamed"})).json()
    assert changed == job | {"name": "Renamed"}
    changed = (await client.put(url, json={"audio_language": None, "subtitle_enabled": None, "name": None})).json()
    assert (changed["audio_language"], changed["subtitle_enabled"], changed["subtitle_language"], changed["name"]) == (
        None, None, "eng", "Renamed",
    )
    changed = (await client.put(url, json={"schedule_type": "daily", "time_of_day": "7:00"})).json()
    assert (changed["schedule_type"], changed["time_of_day"], changed["days_of_week"]) == ("daily", "07:00", None)
    timer = await sched.scheduler.get_schedule(f"playback_{job['id']}")
    assert int(timer.next_fire_time.timestamp()) == changed["next_run_timestamp"]
    later = in_future(30)
    changed = (await client.put(url, json={"schedule_type": "once", "scheduled_time": later})).json()
    assert (changed["scheduled_time"], changed["time_of_day"]) == (later, None)


@pytest.mark.parametrize("change, status", [
    ({"time_of_day": "99:99"}, 422),
    ({"days_of_week": ""}, 422),
    ({"schedule_type": "once"}, 422),
    ({"schedule_type": "once", "scheduled_time": "2020-01-01T10:00:00"}, 400),
    ({"scheduled_time": "soon"}, 422),
])
async def test_invalid_update_leaves_the_timer_alone(client, change, status):
    job = (await client.post("/api/schedule", json=weekly())).json()
    before = await sched.scheduler.get_schedule(f"playback_{job['id']}")
    error(await client.put(f"/api/schedule/{job['id']}", json=change), status)
    assert (await client.get("/api/schedule")).json() == [job]
    after = await sched.scheduler.get_schedule(f"playback_{job['id']}")
    assert after.next_fire_time == before.next_fire_time


async def test_update_is_undone_if_the_timer_cannot_be_set(client, world):
    job = (await client.post("/api/schedule", json=weekly())).json()
    await sched.stop_scheduler()
    error(await client.put(f"/api/schedule/{job['id']}", json={"time_of_day": "21:00"}), 503)
    assert (await world.job(job["id"])).time_of_day == "20:30"


async def test_new_time_revives_a_finished_job(client, world):
    job = await world.add_job(status="failed", error_message="No TV", scheduled_time=world.local(-HOUR))
    url = f"/api/schedule/{job.id}"
    assert (await client.put(url, json={"name": "Still failed"})).json()["status"] == "failed"
    changed = (await client.put(url, json={"scheduled_time": in_future()})).json()
    assert (changed["status"], changed["error_message"]) == ("pending", None)
    assert await timer_ids() == {f"playback_{job.id}"}


async def test_unknown_jobs(client):
    for method, path, body in (
        ("PUT", "", {"name": "x"}), ("DELETE", "", None), ("POST", "/enabled", {"enabled": True}),
        ("POST", "/skip-next", {"skip": True}), ("POST", "/run", None), ("POST", "/stop", None),
    ):
        assert error(await client.request(method, f"/api/schedule/nope{path}", json=body), 404) == "Job not found"


async def test_enable_and_skip(client, world):
    job = (await client.post("/api/schedule", json=weekly())).json()
    url = f"/api/schedule/{job['id']}"
    skipped = (await client.post(f"{url}/skip-next", json={"skip": True})).json()
    assert skipped["skip_next"] and skipped["next_run_timestamp"] - job["next_run_timestamp"] >= 7 * 24 * HOUR - HOUR
    assert (await client.post(f"{url}/skip-next", json={"skip": False})).json() == job
    await client.post(f"{url}/skip-next", json={"skip": True})
    off = (await client.post(f"{url}/enabled", json={"enabled": False})).json()
    assert (off["enabled"], off["skip_next"], off["next_run_at"]) == (False, False, None)
    assert await timer_ids() == set()
    assert (await client.post(f"{url}/enabled", json={"enabled": True})).json() == job
    assert await timer_ids() == {f"playback_{job['id']}"}

    once = await create(client)
    error(await client.post(f"/api/schedule/{once['id']}/skip-next", json={"skip": True}), 409)
    past = await world.add_job(enabled=False, scheduled_time=world.local(-HOUR))
    assert "future" in error(await client.post(f"/api/schedule/{past.id}/enabled", json={"enabled": True}), 400)
    assert "enabled" in error(await client.post(f"{url}/enabled", json={}), 422).lower()


# --- Running ---
async def test_run_now_retry_and_history(client, world):
    job = (await client.post("/api/schedule", json=weekly())).json()
    url = f"/api/schedule/{job['id']}"
    world.provider.accepts = PlaybackError("The player refused")
    response = await client.post(f"{url}/run")
    assert (response.status_code, response.json()["status"]) == (202, "running")
    await world.finish()
    failed, = (await client.get("/api/schedule")).json()
    assert (failed["status"], failed["last_run_status"], failed["last_run_error"], failed["attempts"]) == (
        "pending", "failed", "The player refused", 3,
    )
    assert failed["last_run_timestamp"] and failed["next_run_at"] and failed["error_message"] is None
    assert await timer_ids() == {f"playback_{job['id']}"}

    world.provider.accepts = True
    world.clock.wall += 5
    await client.post(f"{url}/run")
    await world.finish()
    newest, oldest = (await client.get("/api/history")).json()
    assert (newest["trigger"], newest["status"], newest["job_id"]) == ("retry", "completed", job["id"])
    assert (oldest["trigger"], oldest["status"], oldest["message"]) == ("manual", "failed", "The player refused")
    assert set(newest) == {
        "id", "job_id", "job_name", "trigger", "status", "stage", "attempts", "message", "media_provider",
        "scheduled_for", "started_at", "started_timestamp", "finished_at", "finished_timestamp",
    }
    assert newest["finished_timestamp"] - newest["started_timestamp"] >= 2 * HOUR
    assert len((await client.get("/api/history?limit=1")).json()) == 1
    assert (await client.get("/api/history?job_id=other")).json() == []
    error(await client.get("/api/history?limit=0"), 422)

    assert (await client.delete(url)).status_code == 204
    history = (await client.get("/api/history")).json()
    assert [(run["job_id"], run["job_name"]) for run in history] == [(None, "Movie night")] * 2


async def test_live_progress_and_conflicts_while_running(client, world):
    job = await running(world, **{"schedule_type": "daily", "time_of_day": "20:00"})
    url = f"/api/schedule/{job.id}"
    live, = (await client.get("/api/schedule")).json()
    assert (live["status"], live["stage"], live["now_playing"]) == ("running", "playing", "Title m1")
    assert live["stage_message"] and live["duration_seconds"] == 2 * HOUR and live["position_seconds"] is not None
    assert live["turn_off_timestamp"] == pytest.approx(world.clock.time() + 2 * HOUR, abs=90)
    assert live["turn_off_at"] and live["started_at"]
    assert (await client.get("/api/health")).json()["active_job_id"] == job.id
    error(await client.put(url, json={"name": "x"}), 409)
    error(await client.post(f"{url}/run"), 409)

    stopped = await client.post(f"{url}/stop")
    assert (stopped.json()["status"], stopped.json()["last_run_status"]) == ("pending", "stopped")
    assert stopped.json()["stage"] is None
    assert world.provider.calls[-1] == "stop" and "sleep" not in world.tv.calls
    error(await client.post(f"{url}/stop"), 409)


async def test_stop_can_also_sleep_the_tv(client, world):
    job = await running(world)
    stopped = await client.post(f"/api/schedule/{job.id}/stop", json={"sleep_tv": True})
    assert stopped.json()["status"] == "cancelled" and world.tv.calls[-1] == "sleep"


@pytest.mark.parametrize("how", ["stopped", "failed", "completed", "replaced"])
async def test_trying_a_one_time_job_early_keeps_its_scheduled_time(client, world, how):
    world.provider.library["m1"] = 20 * MINUTE
    created = (await client.post("/api/schedule", json={
        "name": "Shabbat movie", "jellyfin_item_id": "m1", "item_type": "Movie", "scheduled_time": in_future(5),
    })).json()
    url = f"/api/schedule/{created['id']}"
    if how == "failed":
        world.provider.session = None
    if how in ("stopped", "replaced"):
        world.tv.block = asyncio.Event()
    assert (await client.post(f"{url}/run")).status_code == 202
    assert await sched.count_timers() == 0
    if how == "stopped":
        await client.post(f"{url}/stop")
    elif how == "replaced":
        await client.post("/api/play-now", json={"item_ids": ["m1"]})
        world.tv.block.set()
    await world.finish()

    job = next(j for j in (await client.get("/api/schedule")).json() if j["id"] == created["id"])
    assert (job["status"], job["error_message"], job["stage"]) == ("pending", None, None)
    assert job["last_run_status"] == ("stopped" if how == "replaced" else how)
    assert bool(job["last_run_error"]) is (how != "completed")
    assert job["next_run_timestamp"] == created["next_run_timestamp"]
    timer, = await sched.scheduler.get_schedules()
    assert timer.next_fire_time.timestamp() == created["next_run_timestamp"]


async def test_early_try_cut_off_by_a_restart_keeps_the_scheduled_time(client, world):
    world.tv.block = asyncio.Event()
    job = await world.add_job(scheduled_time=world.local(5 * HOUR))
    await sched.start_run(job.id, "manual")
    await until(lambda: world.tv.calls)
    await sched.stop_scheduler()
    world.clock.wall += HOUR
    await sched.start_scheduler()
    job = await world.job(job.id)
    assert (job.status, job.last_run_status) == ("pending", "failed")
    assert await sched.count_timers() == 1


async def test_early_try_that_runs_past_the_scheduled_time_is_not_repeated(client, world):
    job = await world.add_job(scheduled_time=world.local(HOUR))
    await sched.start_run(job.id, "manual")
    await world.finish()  # Two hours later
    assert (await world.job(job.id)).status == "completed"
    assert await sched.count_timers() == 0


@pytest.mark.parametrize("stop", [False, True])
async def test_deleting_a_running_job(client, world, stop):
    job = await running(world)
    assert (await client.delete(f"/api/schedule/{job.id}?stop={str(stop).lower()}")).status_code == 204
    world.gate.set()
    await asyncio.sleep(0.05)
    assert sched.active_run() is None
    assert ("stop" in world.provider.calls) is stop and "sleep" not in world.tv.calls
    assert (await client.get("/api/schedule")).json() == []
    run, = (await client.get("/api/history")).json()
    assert (run["job_id"], run["status"]) == (None, "stopped")


async def test_play_now_returns_at_once(client, world):
    world.tv.block = asyncio.Event()
    world.provider.library["e2"] = HOUR
    response = await client.post("/api/play-now", json={"item_ids": ["m1", "e2"], "name": "Two things"})
    body = response.json()
    assert (response.status_code, body["status"]) == (202, "running")
    assert set(body) == {"message", "job_id", "status", "turn_off_at", "turn_off_timestamp"}
    listed, = (await client.get("/api/schedule")).json()
    assert (listed["id"], listed["name"], listed["status"]) == (body["job_id"], "Two things", "running")
    assert listed["stage"]
    world.tv.block.set()
    await world.finish()
    assert "play m1,e2" in world.provider.calls
    assert (await client.get("/api/history")).json()[0]["trigger"] == "manual"
    assert "item" in error(await client.post("/api/play-now", json={"item_ids": []}), 422)


async def test_play_playlist_now(client, world):
    playlist = await world.add_playlist("m1", "m1")
    url = f"/api/playlists/{playlist.id}/play-now"
    response = await client.post(url)
    assert response.status_code == 202
    assert response.json()["turn_off_timestamp"] == pytest.approx(time.time() + 2 * HOUR, abs=10)
    await world.finish()
    assert world.tv.calls == ["prepare", "sleep"]
    assert (await client.post(url, json={"auto_turn_off": False, "audio_language": "heb"})).status_code == 202
    await world.finish()
    assert world.provider.tracks["audio_language"] == "heb" and world.tv.calls == ["prepare", "sleep", "prepare"]
    error(await client.post("/api/playlists/nope/play-now"), 404)
    empty = await world.add_playlist()
    assert "empty" in error(await client.post(f"/api/playlists/{empty.id}/play-now"), 400)


# --- Playlists ---
async def test_playlist_editing(client, world):
    playlist = (await client.post("/api/playlists", json={"name": " Kids "})).json()
    assert (playlist["name"], playlist["items"]) == ("Kids", [])
    url = f"/api/playlists/{playlist['id']}"
    for item in ("a", "b", "c"):
        body = {"jellyfin_item_id": item, "name": item, "item_type": "Episode", "runtime_minutes": 20}
        playlist = (await client.post(f"{url}/items", json=body)).json()
    a, b, c = (item["id"] for item in playlist["items"])
    assert playlist["total_runtime_minutes"] == 60 and playlist["items"][0]["media_provider"] == "jellyfin"
    playlist = (await client.post(f"{url}/reorder", json={"item_ids": [c, a]})).json()
    assert [item["id"] for item in playlist["items"]] == [c, a, b]
    playlist = (await client.delete(f"{url}/items/{c}")).json()
    assert [(item["id"], item["order"]) for item in playlist["items"]] == [(a, 0), (b, 1)]
    await client.post(f"{url}/items", json={"jellyfin_item_id": "d", "name": "d"})
    playlist = (await client.put(url, json={"name": "Renamed"})).json()
    assert [item["jellyfin_item_id"] for item in playlist["items"]] == ["a", "b", "d"]
    assert (await client.get("/api/playlists")).json() == [playlist]
    for kind in ("Series", "Season"):
        body = {"jellyfin_item_id": "s", "name": "s", "item_type": kind}
        assert "Pick an episode" in error(await client.post(f"{url}/items", json=body), 400)
    error(await client.post("/api/playlists", json={"name": " "}), 422)
    error(await client.get("/api/playlists/nope"), 404)


async def test_playlist_availability(client, world):
    playlist = await world.add_playlist("m1", "gone")
    url = f"/api/playlists/{playlist.id}"
    assert [i["available"] for i in (await client.get(url)).json()["items"]] == [None, None]
    assert [i["available"] for i in (await client.get(f"{url}?check=true")).json()["items"]] == [True, False]
    world.provider.unreachable = 1
    assert [i["available"] for i in (await client.get(f"{url}?check=true")).json()["items"]] == [None, None]


async def test_deleting_playlists(client, world):
    playlist = await world.add_playlist("m1", "m1")
    url = f"/api/playlists/{playlist.id}"
    job = await create(client, target_type="playlist", jellyfin_item_id=playlist.id, name="Shabbat")
    await world.add_job(target_type="playlist", jellyfin_item_id=playlist.id, status="completed")
    assert '"Shabbat"' in error(await client.delete(url), 409)
    assert (await client.get(url)).status_code == 200
    assert (await client.delete(f"{url}?force=true")).status_code == 204
    assert job["id"] not in [j["id"] for j in (await client.get("/api/schedule")).json()]
    assert await timer_ids() == set()
    async with database.AsyncSessionLocal() as session:
        assert (await session.execute(select(PlaylistItem))).all() == []
    error(await client.delete(url), 404)


# --- Settings ---
async def test_settings_round_trip(client, world):
    started = time.monotonic()
    settings = (await client.get("/api/settings?check=false")).json()
    assert time.monotonic() - started < 1 and world.tv.calls == []
    assert (settings["app_timezone"], settings["pause_limit_minutes"]) == ("Asia/Jerusalem", 60)
    assert settings["adb_message"]
    body = {"plex_url": "http://p", "plex_token": "t", "tv_ip": "10.0.0.5", "pause_limit_minutes": 45}
    saved = await client.post("/api/settings", json=body)
    assert saved.status_code == 200 and body.items() <= saved.json().items()
    saved = (await client.post("/api/settings", json={"plex_url": ""})).json()
    assert (saved["plex_url"], saved["plex_token"]) == ("", "t")
    assert (await client.get("/api/settings?check=false")).json() == saved
    for bad in (
        {"app_timezone": "Mars/Base"}, {"app_timezone": ""}, {"pause_limit_minutes": 4}, {"pause_limit_minutes": 721},
        {"adb_port": 0}, {"adb_port": 70000}, {"media_provider": "kodi"}, {"tv_type": "lg"},
    ):
        error(await client.post("/api/settings", json=bad), 422)
    assert (await client.get("/api/settings?check=false")).json() == saved


async def test_settings_check_reports_problems(client, world):
    await client.post("/api/settings", json={"tv_ip": "10.0.0.5"})
    checked = (await client.get("/api/settings")).json()
    assert (checked["jellyfin_connected"], checked["jellyfin_users"][0]["name"]) == (True, "Me")
    assert (checked["adb_state"], checked["adb_is_ready"]) == ("device", True)
    world.tv.status = {"state": "offline", "is_ready": False, "message": ""}
    assert (await client.get("/api/settings")).json()["adb_message"]


async def test_failed_settings_save_is_an_error(client, monkeypatch):
    async def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(main, "save_active_settings", fail)
    assert "could not be saved" in error(await client.post("/api/settings", json={"tv_ip": "10.0.0.5"}), 500)


async def test_time_zone_change_keeps_displayed_times(client):
    recurring = (await client.post("/api/schedule", json=weekly())).json()
    assert (await client.post("/api/settings", json={"app_timezone": "Europe/London"})).status_code == 200
    moved, = (await client.get("/api/schedule")).json()
    assert moved["time_of_day"] == "20:30" and moved["next_run_at"][11:16] == "20:30"
    assert moved["next_run_timestamp"] != recurring["next_run_timestamp"]
    timer = await sched.scheduler.get_schedule(f"playback_{recurring['id']}")
    assert int(timer.next_fire_time.timestamp()) == moved["next_run_timestamp"]
    assert (await client.get("/api/health")).json()["timezone"] == "Europe/London"


async def test_connection_tests(client, world):
    result = (await client.get("/api/jellyfin/test?url=http://new&api_key=k")).json()
    assert result["connected"] and result["users"][0]["id"] == "u"
    assert (world.configs[-1]["jellyfin_url"], world.configs[-1]["jellyfin_api_key"]) == ("http://new", "k")
    assert not (await client.get("/api/plex/test")).json()["connected"]
    assert (await client.get("/api/plex/test?url=http://p&token=t")).json()["connected"]
    assert world.configs[-1]["media_provider"] == "plex"


# --- TV ---
async def test_tv_status_is_shared_and_cached(client, world):
    world.provider.override = PlaybackState("paused", "m1", "Movie 1", 10, 100)
    world.tv.awake = True
    results = await asyncio.gather(*(client.get("/api/tv/status") for _ in range(5)))
    status = results[0].json()
    assert all(result.json() == status for result in results) and world.tv.calls == ["status"]
    assert (status["playback_state"], status["now_playing"], status["screen_on"]) == ("paused", "Movie 1", True)
    assert (status["session_found"], status["adb_reachable"], status["is_active"]) == (True, True, False)
    assert (status["tv_type"], status["media_provider"], status["suggested_tv_ip"]) == ("android", "jellyfin", None)
    assert status["checked_timestamp"] == pytest.approx(time.time(), abs=5)
    await client.post("/api/settings", json={"tv_device_name": "Other"})
    await client.get("/api/tv/status")
    assert world.tv.calls == ["status"] * 2


async def test_tv_status_when_nothing_answers(client, world):
    world.provider.session = ProviderError("down")
    world.tv.status = {"state": "offline", "is_ready": False, "message": ""}
    status = (await client.get("/api/tv/status")).json()
    assert (status["playback_state"], status["screen_on"], status["session_found"]) == ("unknown", None, False)
    assert status["adb_message"]
    main._tv_status.clear()
    world.provider.session = None
    assert (await client.get("/api/tv/status")).json()["playback_state"] == "idle"


async def test_tv_status_never_hangs(client, world, monkeypatch):
    monkeypatch.setattr(main, "TV_STATUS_BUDGET", 0.3)

    async def hang(*_, **__):
        await asyncio.sleep(60)

    world.provider.find_tv_session = world.tv.get_detailed_status = world.provider.list_tv_candidates = hang
    await client.post("/api/settings", json={"tv_ip": "10.0.0.5"})
    started = time.monotonic()
    status = (await client.get("/api/tv/status")).json()
    assert time.monotonic() - started < 2
    assert (status["playback_state"], status["adb_state"]) == ("unknown", "offline") and "10.0.0.5" in status["adb_message"]


async def test_moved_tv_is_suggested(client, world, monkeypatch):
    async def listening(ip, port):
        probed.append((ip, port))
        return ip == "10.0.0.7"

    probed = []
    monkeypatch.setattr(main, "_accepts_connections", listening)
    world.provider.candidates = [
        {"name": "Old", "ip": "10.0.0.5", "client": "TV"}, {"name": "Off", "ip": "10.0.0.6", "client": "TV"},
        {"name": "TCL", "ip": "10.0.0.7", "client": "TV"},
    ]
    world.tv.status = {"state": "offline", "is_ready": False, "message": "Off the network"}
    await client.post("/api/settings", json={"tv_ip": "10.0.0.5"})
    for _ in range(2):
        status = (await client.get("/api/tv/status")).json()
        assert (status["suggested_tv_ip"], status["suggested_tv_name"]) == ("10.0.0.7", "TCL")
        main._tv_status.clear()
    assert probed == [("10.0.0.6", 5555), ("10.0.0.7", 5555)]  # Searched once, never the configured address
    main._tv_suggestion.clear()
    await client.post("/api/settings", json={"tv_type": "samsung", "samsung_tv_ip": "10.0.0.5"})
    status = (await client.get("/api/tv/status")).json()
    assert status["suggested_tv_ip"] is None and status["configured_tv_ip"] == "10.0.0.5"


async def test_port_probe():
    server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    assert await main._accepts_connections("127.0.0.1", port)
    server.close()
    await server.wait_closed()
    assert not await main._accepts_connections("127.0.0.1", port)


async def test_adb_connect_saves_only_valid_supplied_addresses(client):
    assert "required" in error(await client.post("/api/tv/adb-connect", json={}), 400)
    for bad in ({"ip": "10.0.0"}, {"ip": "-evil"}, {"ip": "10.0.0.8", "port": 0}):
        error(await client.post("/api/tv/adb-connect", json=bad), 422)
    assert (await client.get("/api/settings?check=false")).json()["tv_ip"] == ""
    result = (await client.post("/api/tv/adb-connect", json={"ip": " 10.0.0.8 "})).json()
    assert (result["state"], result["is_ready"], result["configured_ip"]) == ("device", True, "10.0.0.8")
    settings = (await client.get("/api/settings?check=false")).json()
    assert (settings["tv_ip"], settings["adb_port"]) == ("10.0.0.8", 5555)


async def test_tv_buttons(client, world):
    assert (await client.post("/api/tv/test-wake")).status_code == 200
    assert world.tv.calls == ["wake"]  # No app is opened
    world.tv.wakes = False
    assert error(await client.post("/api/tv/test-wake"), 502) == "The screen did not turn on"
    assert (await client.post("/api/tv/test-sleep")).status_code == 200
    world.tv.sleeps = [False]
    assert error(await client.post("/api/tv/test-sleep"), 502) == "No answer"
    assert (await client.post("/api/tv/test-launch")).status_code == 200


async def test_samsung_endpoints(client, world):
    world.tv.status = {"state": "on", "is_ready": True, "message": "On", "configured_ip": "10.0.0.5"}
    assert (await client.get("/api/tv/samsung/status")).json()["state"] == "on"
    error(await client.post("/api/tv/samsung/wake", json={}), 400)
    await client.post("/api/settings", json={"samsung_tv_ip": "10.0.0.5"})
    world.tv.token = "paired"
    assert (await client.post("/api/tv/samsung/wake", json={})).status_code == 200
    assert world.tv.calls[-1] == "wake"
    assert (await main.load_config())["samsung_ws_token"] == "paired"
    assert (await client.post("/api/tv/samsung/launch-app", json={"app_id": "x"})).status_code == 200


# --- Library ---
async def test_search_pages_share_one_query(client, world):
    first = await client.get("/api/search?q=mo&limit=2")
    assert (first.headers["x-total-count"], [m["id"] for m in first.json()]) == ("5", ["m0", "m1"])
    rest = await client.get("/api/search?q=mo&limit=500&offset=2")
    assert [m["id"] for m in rest.json()] == ["m2", "m3", "m4"]
    assert world.provider.calls == ["search mo"]
    assert len((await client.get("/api/media")).json()) == 5
    error(await client.get("/api/search?limit=501"), 422)


async def test_search_failures_are_not_remembered(client, world):
    working, world.provider.media = world.provider.media, ProviderError("Could not connect to Plex")
    assert error(await client.get("/api/search"), 502) == "Could not connect to Plex"
    world.provider.media = working
    assert (await client.get("/api/search")).status_code == 200


async def test_seasons_and_episodes(client):
    assert error(await client.get("/api/series/s/seasons"), 502) == "Plex did not answer in time"
    assert (await client.get("/api/series/s/episodes?season_id=1")).json()[0]["name"] == "Pilot"


async def test_images(client, world, monkeypatch):
    replies = {
        "/ok": httpx.Response(200, content=b"png", headers={"content-type": "image/png"}),
        "/missing": httpx.Response(404, text="<html>"),
        "/broken": httpx.Response(500),
        "/login": httpx.Response(200, text="<html>", headers={"content-type": "text/html"}),
    }
    seen = []

    def answer(request):
        seen.append(request.headers.get("x-token"))
        if request.url.path not in replies:
            raise httpx.ConnectError("refused")
        return replies[request.url.path]

    monkeypatch.setattr(main, "httpx", SimpleNamespace(
        HTTPError=httpx.HTTPError, InvalidURL=httpx.InvalidURL,
        AsyncClient=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    ))
    image = await client.get("/api/image/ok")
    assert (image.content, image.headers["content-type"]) == (b"png", "image/png")
    assert image.headers["cache-control"] == "public, max-age=86400" and seen == ["secret"]
    for item, status in (("missing", 404), ("broken", 502), ("login", 502), ("unreachable", 502)):
        response = await client.get(f"/api/image/{item}")
        error(response, status)
        assert "cache-control" not in response.headers

    for problem, status in ((NotFoundError("Not in this library"), 404), (ProviderError("Not configured"), 502)):
        def refuse(*_, **__):
            raise problem

        world.provider.get_image_url = refuse
        assert error(await client.get("/api/image/x"), status) == str(problem)


# --- Health, pages and unexpected errors ---
async def test_health(client, world, caplog):
    await create(client)
    response = await client.get("/api/health")
    health = response.json()
    assert (response.status_code, health["status"], health["version"]) == (200, "ok", "1.3.0")
    assert (health["scheduler_running"], health["database_ok"], health["timezone"]) == (True, True, "Asia/Jerusalem")
    assert (health["scheduled_jobs"], health["active_job_id"], health["detail"]) == (1, None, None)
    assert health["server_timestamp"] == pytest.approx(time.time(), abs=5)
    assert "time zone" not in caplog.text  # The container checks every 30 seconds
    assert world.tv.calls == [] and "wait" not in " ".join(world.provider.calls)
    await sched.stop_scheduler()
    response = await client.get("/api/health")
    assert (response.status_code, response.json()["status"]) == (503, "degraded")
    assert not response.json()["scheduler_running"] and "not running" in response.json()["detail"]


async def test_health_without_a_database(client, monkeypatch):
    def broken():
        raise OSError("disk gone")

    monkeypatch.setattr(main, "AsyncSessionLocal", broken)
    response = await client.get("/api/health")
    assert "database" in error(response, 503)
    assert (response.json()["database_ok"], response.json()["timezone"]) == (False, "Asia/Jerusalem")


async def test_index_is_revalidated(client):
    page = await client.get("/")
    assert (page.status_code, page.headers["cache-control"]) == (200, "no-cache")
    assert (await client.get("/static/app.js")).status_code == 200


async def test_other_errors_keep_the_same_shape(client, monkeypatch):
    async def crash(*_):
        raise KeyError("secret internals")

    assert error(await client.get("/api/nope"), 404)
    monkeypatch.setattr(main, "_get_timezone", crash)
    assert "secret" not in error(await client.get("/api/schedule"), 500)
    response = await client.post("/api/schedule", content=b"{not json", headers={"content-type": "application/json"})
    error(response, 422)


async def test_lifespan_starts_and_stops_everything(world):
    async with main.lifespan(main.app):
        assert sched.is_scheduler_running()
    assert not sched.is_scheduler_running()


async def test_startup_continues_after_a_crash_mid_run(world):
    """A job still marked running, whose timer had already been consumed."""
    job = await running(world)
    await sched.stop_scheduler()
    world.gate.set()
    async with main.lifespan(main.app):
        await until(lambda: world.runs(status="completed"))
        assert (await world.job(job.id)).status == "completed"
    assert world.provider.calls.count("play m1") == 1
