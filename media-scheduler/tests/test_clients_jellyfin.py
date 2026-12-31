"""Jellyfin client against a simulated server behind httpx.MockTransport."""
import asyncio
import functools

import httpx
import pytest

from app.jellyfin_client import JellyfinClient
from app.media_provider import PlaybackError, ProviderError, language_matches, matches_by_name, private_ipv4
from app.provider_factory import get_media_provider

TICKS = 10_000_000
A, B, C = "a" * 32, "b" * 32, "c" * 32
MISSING = "f" * 32


def session(id, device="TCL Smart TV Pro", client="Jellyfin for Android TV", control=True, address="10.0.0.50:41234",
            active="2026-12-31T10:00:00Z", item=None, paused=False, position=60, device_id=None):
    s = {"Id": id, "DeviceId": device_id or f"dev-{id}", "DeviceName": device, "Client": client,
         "SupportsRemoteControl": control, "RemoteEndPoint": address, "LastActivityDate": active,
         "PlayState": {"IsPaused": paused, "PositionTicks": position * TICKS}}
    if item:
        s["NowPlayingItem"] = {"Id": item, "Name": "Pilot", "SeriesName": "Show", "RunTimeTicks": 1500 * TICKS}
    return s


BROWSER = session("web", device="Chrome", client="Jellyfin Web", address="10.0.0.7")
PHONE = session("phone", device="Living Room TV remote", client="Jellyfin Android", address="10.0.0.8")


class FakeJellyfin:
    def __init__(self):
        self.items = {i: {"Id": i, "Name": f"Item {i[0]}", "Type": "Movie", "RunTimeTicks": 5400 * TICKS}
                      for i in (A, B, C)}
        self.listing = []
        self.folders = []
        self.sessions = []
        self.play_status = 204
        self.down = None
        self.log = []

    def sent(self, method, path):
        return [r for r in self.log if (r.method, r.url.path) == (method, path)]

    def handle(self, request):
        self.log.append(request)
        assert request.headers["X-Emby-Token"] == "key" and "key" not in str(request.url)
        if isinstance(self.down, int):
            return httpx.Response(self.down, html="<html>error</html>")
        if self.down:
            raise self.down("down")
        path, q = request.url.path, request.url.params
        if path == "/Users":
            return httpx.Response(200, json=[
                {"Id": "u1", "Name": "Kid"}, {"Id": "u2", "Name": "Admin", "Policy": {"IsAdministrator": True}}])
        if path == "/System/Info":
            return httpx.Response(200, json={"ServerName": "Home", "Version": "12.4.0", "Id": "srv"})
        if path == "/Library/MediaFolders":
            return httpx.Response(200, json={"Items": self.folders})
        if path == "/Items" and "ids" in q:
            return self.page([self.items[i] for i in q["ids"].split(",") if i in self.items])
        if path == "/Items":
            found = self.listing
            if "searchTerm" in q:
                found = [i for i in found if q["searchTerm"].lower() in i["Name"].lower()]
            if "parentId" in q:
                found = [i for i in found if i.get("ParentId") == q["parentId"]]
            if "genres" in q:
                found = [i for i in found if q["genres"] in i.get("Genres", [])]
            found = [i for i in found if i["Type"] in q["includeItemTypes"].split(",")]
            start = int(q.get("startIndex", 0))
            return self.page(found[start:start + int(q.get("limit", 9999))], len(found))
        if path.startswith("/Shows/"):
            return self.page([])
        if path == "/Sessions":
            return httpx.Response(200, json=self.sessions)
        if path.startswith("/Sessions/"):
            return httpx.Response(self.play_status)
        raise AssertionError(f"unexpected request {request.method} {path}")

    @staticmethod
    def page(items, total=None):
        return httpx.Response(200, json={"Items": items, "TotalRecordCount": len(items) if total is None else total})


@pytest.fixture
def server(monkeypatch):
    fake = FakeJellyfin()
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(fake.handle))
    )
    return fake


@pytest.fixture
def slept(monkeypatch):
    calls = []
    real_sleep = asyncio.sleep

    async def sleep(seconds, *args):
        calls.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return calls


def make(name="Living Room TV", tv_ip=""):
    return JellyfinClient("http://10.0.0.2:8096/", "key", "user", name, tv_ip)


# --- Finding the TV ---------------------------------------------------------

async def test_browser_and_phone_are_never_used(server):
    server.sessions = [BROWSER, PHONE]
    assert await make().find_tv_session() is None
    assert await make("Chrome").find_tv_session() is None
    assert await make("").find_tv_session() is None


async def test_single_tv_app_is_used_when_the_friendly_name_differs(server):
    server.sessions = [BROWSER, PHONE, session("tv")]
    assert (await make().find_tv_session())["id"] == "tv"


async def test_configured_name_wins(server):
    server.sessions = [session("other", device="Bedroom TV", active="2026-12-31T12:00:00Z"), session("tv")]
    assert (await make("TCL Smart TV").find_tv_session())["id"] == "tv"


async def test_several_tvs_prefer_the_configured_address_then_the_latest(server, caplog):
    server.sessions = [
        session("old", address="10.0.0.50", active="2026-12-30T10:00:00Z"),
        session("new", device="Shield", address="10.0.0.60", active="2026-12-31T10:00:00Z"),
    ]
    assert (await make(tv_ip="10.0.0.50").find_tv_session())["id"] == "old"
    assert (await make().find_tv_session())["id"] == "new"
    assert "2 TVs could be" in caplog.text


async def test_closed_app_is_not_controllable(server):
    server.sessions = [session("tv", control=False)]
    assert await make().find_tv_session() is None
    with pytest.raises(PlaybackError, match="not connected"):
        await make().play_on_session("tv", [A])


async def test_find_survives_a_dead_server(server):
    server.down = httpx.ConnectError
    assert await make().find_tv_session() is None


async def test_wait_returns_once_the_app_connects(server, slept):
    real, polls = server.handle, []

    def connects_later(request):
        polls.append(1)
        server.sessions = [session("tv", control=len(polls) > 3)]
        return FakeJellyfin.handle(server, request)

    server.handle = connects_later
    httpx.AsyncClient.keywords["transport"] = httpx.MockTransport(connects_later)
    assert (await make().wait_for_tv_session())["id"] == "tv"
    assert slept == [2.5] * 3


async def test_wait_lets_the_right_tv_arrive_before_settling_for_another(server, slept):
    bedroom = session("bedroom", device="Bedroom TV", address="10.0.0.60")
    server.sessions = [bedroom]
    assert (await make(tv_ip="10.0.0.50").wait_for_tv_session())["id"] == "bedroom"
    assert 10 <= sum(slept) <= 15
    slept.clear()
    server.sessions = [bedroom, session("tv")]
    assert (await make(tv_ip="10.0.0.50").wait_for_tv_session())["id"] == "tv"
    assert slept == []


async def test_wait_gives_up(server, slept):
    assert await make().wait_for_tv_session(timeout=5, interval=2) is None
    assert slept == [2, 2, 1]


# --- Playback ---------------------------------------------------------------

async def test_play(server):
    server.sessions = [session("tv")]
    assert await make().play_on_session("tv", [B, A])
    q = server.sent("POST", "/Sessions/tv/Playing")[0].url.params
    assert (q["playCommand"], q["itemIds"]) == ("PlayNow", f"{B},{A}")
    assert "audioStreamIndex" not in q and "subtitleStreamIndex" not in q


@pytest.mark.parametrize("ids, reason", [
    ([], "nothing to play"), ([A, MISSING], "1 of 2 items"), (["12345"], "no longer"),
])
async def test_unplayable_requests_send_nothing(server, ids, reason):
    server.sessions = [session("tv")]
    with pytest.raises(PlaybackError, match=reason):
        await make().play_on_session("tv", ids)
    assert not [r for r in server.log if r.method == "POST"]


async def test_series_is_refused(server):
    server.sessions, server.items[A]["Type"] = [session("tv")], "Series"
    with pytest.raises(PlaybackError, match="Pick an episode"):
        await make().play_on_session("tv", [A])


async def test_play_failures_raise(server):
    server.sessions, server.play_status = [session("tv")], 500
    with pytest.raises(PlaybackError, match="HTTP 500"):
        await make().play_on_session("tv", [A])
    server.down = httpx.ReadTimeout
    with pytest.raises(PlaybackError, match="did not answer"):
        await make().play_on_session("tv", [A])


STREAMS = [
    {"Index": 1, "Type": "Audio"},  # No language: used to match everything
    {"Index": 2, "Type": "Audio", "Language": "eng"},
    {"Index": 3, "Type": "Audio", "Language": "jpn"},
    {"Index": 4, "Type": "Subtitle", "Language": "eng", "IsForced": True},
    {"Index": 5, "Type": "Subtitle", "Language": "eng"},
    {"Index": 6, "Type": "Subtitle", "Language": "heb", "IsDefault": True},
]


@pytest.mark.parametrize("prefs, expected", [
    ({"audio_language": "jpn"}, {"audioStreamIndex": "3"}),
    ({"audio_language": "ja"}, {"audioStreamIndex": "3"}),
    ({"audio_language": "ger"}, {}),
    ({"subtitle_enabled": False}, {"subtitleStreamIndex": "-1"}),
    ({"subtitle_enabled": True}, {"subtitleStreamIndex": "6"}),
    ({"subtitle_enabled": True, "subtitle_language": "eng"}, {"subtitleStreamIndex": "5"}),
    ({"subtitle_enabled": True, "subtitle_language": "rus"}, {}),
])
async def test_track_choice(server, prefs, expected):
    server.sessions, server.items[A]["MediaStreams"] = [session("tv")], STREAMS
    await make().play_on_session("tv", [A], **prefs)
    q = dict(server.sent("POST", "/Sessions/tv/Playing")[0].url.params)
    assert {k: v for k, v in q.items() if "Stream" in k} == expected


# --- Playback state ---------------------------------------------------------

async def test_state(server):
    server.sessions = [session("web", client="Jellyfin Web", item=B), session("tv", item=A)]
    state = await make().get_playback_state("tv")
    assert (state.state, state.item_id, state.title) == ("playing", A, "Show - Pilot")
    assert (state.position_seconds, state.duration_seconds, state.session_id) == (60, 1500, "tv")
    server.sessions = [session("tv", item=A, paused=True)]
    assert (await make().get_playback_state("tv")).state == "paused"
    server.sessions = [session("tv")]
    assert (await make().get_playback_state("tv")).state == "idle"


async def test_state_follows_the_tv_to_a_new_session(server):
    client = make("")
    server.sessions = [session("tv1", device_id="tcl")]
    await client.find_tv_session()
    server.sessions = [
        session("tv1", device_id="tcl"), session("tv2", device_id="tcl", item=A), session("tv3", item=B),
    ]
    state = await client.get_playback_state("tv1")
    assert (state.state, state.item_id, state.session_id) == ("playing", A, "tv2")
    server.sessions = server.sessions[1:]
    assert (await client.get_playback_state("tv1")).session_id == "tv2"


async def test_state_after_a_service_restart_uses_a_certain_match_only(server):
    server.sessions = [session("new-id", item=A), session("bedroom", address="10.0.0.60", item=B)]
    assert (await make(tv_ip="10.0.0.50").get_playback_state("old-id")).item_id == A
    assert (await make().get_playback_state("old-id")).state == "idle"


@pytest.mark.parametrize("down", [httpx.ConnectError, httpx.ReadTimeout, 500, 401, 200])
async def test_state_unknown_when_the_server_cannot_say(server, down):
    server.down = down
    assert (await make().get_playback_state("tv")).state == "unknown"


async def test_stop(server):
    server.sessions = [session("tv")]
    assert await make().stop_session("tv")
    assert server.sent("POST", "/Sessions/tv/Playing/Stop")
    server.play_status = 404
    assert await make().stop_session("tv") is False
    server.sessions = []
    assert await make().stop_session("tv") is False
    server.down = httpx.ConnectError
    assert await make().stop_session("tv") is False


# --- Library ----------------------------------------------------------------

async def test_runtimes_are_batched(server):
    server.items[B].pop("RunTimeTicks")
    server.items[C]["LocationType"] = "Virtual"
    dashed = f"{A[:8]}-{A[8:12]}-{A[12:16]}-{A[16:20]}-{A[20:]}"
    server.items[dashed] = server.items[A]
    assert await make().get_items_runtime([A, B, C, MISSING, "12345", A]) == {A: 5400, B: None}
    assert len(server.log) == 1
    assert await make().get_items_runtime([dashed]) == {dashed: 5400}


@pytest.mark.parametrize("down", [httpx.ConnectError, httpx.ReadTimeout, 500, 401])
async def test_failures_are_not_empty_results(server, down):
    server.down = down
    client = make()
    for call in (client.search_media(), client.search_media(category="anime"), client.get_seasons(A),
                 client.get_episodes(A, B), client.get_sessions(), client.get_items_runtime([A]), client.list_users()):
        with pytest.raises(ProviderError):
            await call
    assert (await client.test_connection())["connected"] is False
    assert await client.list_tv_candidates() == []


async def test_browse_pages_through_everything_sorted(server):
    server.listing = [{"Id": str(n), "Name": f"film {n:04}", "Type": "Movie"} for n in range(1200)][::-1]
    results = await make().search_media()
    assert len(results) == 1200 and results[0]["name"] == "film 0000"
    assert len(await make().search_media(limit=30)) == 30
    assert await make().search_media(media_type="Series") == []
    assert [r["name"] for r in await make().search_media("0042")] == ["film 0042"]


async def test_anime(server):
    server.folders = [{"Id": "lib-anime", "Name": "My Anime"}, {"Id": "lib-tv", "Name": "TV"}]
    server.listing = [
        {"Id": "1", "Name": "Zeta", "Type": "Series", "ParentId": "lib-anime"},
        {"Id": "2", "Name": "Akira", "Type": "Movie", "Genres": ["Anime"]},
        {"Id": "3", "Name": "Heat", "Type": "Movie"},
    ]
    results = await make().search_media(category="anime")
    assert [(r["name"], r["genres"]) for r in results] == [("Akira", ["Anime"]), ("Zeta", ["Anime"])]


async def test_seasons_fall_back_to_the_item_query(server):
    server.listing = [{"Id": B, "Name": "Season 1", "Type": "Season", "IndexNumber": 1, "ParentId": A}]
    assert [s["id"] for s in await make().get_seasons(A)] == [B]
    with pytest.raises(ProviderError):
        await make().get_seasons("../Users")
    with pytest.raises(ProviderError):
        await make().get_episodes(A, "../Users")


async def test_connection_test_and_user_choice(server):
    result = await make().test_connection()
    assert result["connected"] and [u["name"] for u in result["users"]] == ["Kid", "Admin"]
    assert await JellyfinClient("http://10.0.0.2", "key", "").get_valid_user_id() == "u2"
    assert not (await JellyfinClient("", "key").test_connection())["connected"]


async def test_tv_candidates(server):
    server.sessions = [
        BROWSER, PHONE, session("public", address="8.8.8.8"), session("local", address="127.0.0.1"),
        session("old", address="[::ffff:10.0.0.61]:5000", active="2026-12-01T00:00:00Z", control=False),
        session("tv", address="10.0.0.50:41234"),
    ]
    assert [c["ip"] for c in await make().list_tv_candidates()] == ["10.0.0.50", "10.0.0.61"]


def test_image_url():
    client = make()
    assert client.get_image_url(A, "abc123").endswith(f"/Items/{A}/Images/Primary?maxWidth=300&tag=abc123")
    assert "evil" not in client.get_image_url(A, "x&evil=1")
    assert "key" not in client.get_image_url(A) and client.get_image_headers()["X-Emby-Token"] == "key"
    with pytest.raises(ProviderError):
        client.get_image_url("../System/Info")


# --- Shared helpers ---------------------------------------------------------

@pytest.mark.parametrize("endpoint, expected", [
    ("192.168.1.5", "192.168.1.5"), ("192.168.1.5:41000", "192.168.1.5"), ("::ffff:192.168.1.5", "192.168.1.5"),
    ("[::ffff:192.168.1.5]:41000", "192.168.1.5"), ("fe80::1", None), ("[fd00::1]:80", None), ("8.8.8.8", None),
    ("127.0.0.1", None), ("169.254.1.1", None), ("0.0.0.0", None), ("", None), (None, None), ("tv.local", None),
])
def test_private_ipv4(endpoint, expected):
    assert private_ipv4(endpoint) == expected


@pytest.mark.parametrize("wanted, label, expected", [
    ("eng", "en-US", True), ("English", "eng", True), ("fre", "fra", True), ("heb", "he", True), ("tlh", "tlh", True),
    ("eng", "", False), ("eng", None, False), ("", "eng", False), ("", "", False), ("eng", "ben", False),
])
def test_language_matches(wanted, label, expected):
    assert language_matches(wanted, label) is expected


@pytest.mark.parametrize("wanted, names, expected", [
    ("Living Room TV", ["TV Living Room TV 2", "living room tv"], ["living room tv"]),
    ("TCL", ["TCL Smart TV Pro"], ["TCL Smart TV Pro"]),
    ("Living Room TV", ["", "TV", "Bedroom"], []),
    ("", ["TV", ""], []),
])
def test_matches_by_name(wanted, names, expected):
    assert [s["device_name"] for s in matches_by_name(wanted, [{"device_name": n} for n in names])] == expected


def test_factory_passes_the_active_tvs_address():
    cfg = {"media_provider": "jellyfin", "tv_type": "samsung", "tv_ip": "10.0.0.1", "samsung_tv_ip": "10.0.0.2",
           "jellyfin_url": "http://x", "jellyfin_api_key": "k", "jellyfin_user_id": "", "tv_device_name": ""}
    client = get_media_provider(cfg)
    assert client.tv_ip == "10.0.0.2" and client.tv_device_name == ""
