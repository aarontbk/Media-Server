"""Plex client against a simulated media server and TV, both behind httpx.MockTransport."""
import asyncio
import functools
import logging
import re
from urllib.parse import unquote_plus

import httpx
import pytest

from app.media_provider import PlaybackError, ProviderError
from app.plex_client import PlexClient
from app.provider_factory import get_media_provider

PMS = "10.0.0.2"
TV = "10.0.0.50"
TOKEN = "secret-token"
TV_ID = "tv-machine-id"

RESOURCES = (
    '<?xml version="1.0"?><MediaContainer size="1"><Player title="Den &amp; TV" protocol="plex" '
    'machineIdentifier="{id}" product="{product}" deviceClass="stb"/></MediaContainer>'
)


def playing(machine_id=TV_ID, state="playing", key="101", address=TV, product="Plex for Android (TV)", **extra):
    return {
        "ratingKey": key, "title": f"Item {key}", "type": "movie", "duration": 7_200_000, "viewOffset": 60_000,
        "Player": {"machineIdentifier": machine_id, "title": "TCL Smart TV Pro", "product": product,
                   "address": address, "state": state}, **extra,
    }


class FakePlex:
    def __init__(self):
        self.items = {
            str(k): {"ratingKey": str(k), "type": "movie", "title": f"Item {k}", "duration": 7_200_000}
            for k in range(101, 109)
        }
        self.sections = [{"key": "1", "title": "Movies", "type": "movie"}, {"key": "2", "title": "TV", "type": "show"}]
        self.section_items = {"1": [], "2": []}
        self.genres = {"1": [], "2": []}
        self.hubs = []
        self.sessions = []
        self.clients = []
        self.queues = {}
        self.bulk_queue = "ok"  # "ok" | "reversed" | "empty"
        self.tv_answers = True
        self.tv_id, self.tv_product = TV_ID, "Plex for Android (TV)"
        self.tv_play = httpx.Response(200, text='<Response code="200" status="OK"/>')
        self.proxy_play = 200
        self.down = None  # An exception class or a status code for every PMS request
        self.log = []

    def paths(self, host=None):
        return [r.url.path for r in self.log if host in (None, r.url.host)]

    def sent(self, path, host=None):
        return [r for r in self.log if r.url.path == path and host in (None, r.url.host)]

    def handle(self, request):
        self.log.append(request)
        return self.tv(request) if request.url.port == 32500 else self.pms(request)

    def tv(self, request):
        if not self.tv_answers or request.url.host != TV:
            raise httpx.ConnectTimeout("timed out")
        if request.url.path == "/resources":
            return httpx.Response(200, text=RESOURCES.format(id=self.tv_id, product=self.tv_product))
        if isinstance(self.tv_play, httpx.Response):
            return self.tv_play
        raise self.tv_play

    def pms(self, request):
        assert request.url.host == PMS
        assert request.headers["X-Plex-Token"] == TOKEN
        if isinstance(self.down, int):
            return httpx.Response(self.down, html="<html>error</html>")
        if self.down:
            raise self.down("down")
        path, q = request.url.path, request.url.params

        def container(**body):
            return httpx.Response(200, json={"MediaContainer": body})

        if path in ("/identity", "/"):
            return container(machineIdentifier="server-id", friendlyName="Home", version="1.43.6")
        if path == "/security/token":
            return container(token="transient-token")
        if path == "/library/sections":
            return container(Directory=self.sections)
        if match := re.fullmatch(r"/library/sections/(\d+)/genre", path):
            return container(Directory=self.genres[match[1]])
        if match := re.fullmatch(r"/library/sections/(\d+)/all", path):
            found = self.section_items[match[1]]
            if "title" in q:
                found = [i for i in found if q["title"].lower() in i["title"].lower()]
            if "genre" in q:
                found = [i for i in found if i.get("genre_id") in q["genre"].split(",")]
            start, size = int(q["X-Plex-Container-Start"]), int(q["X-Plex-Container-Size"])
            return container(totalSize=len(found), Metadata=found[start:start + size])
        if path == "/hubs/search":
            return container(Hub=self.hubs)
        if match := re.fullmatch(r"/library/metadata/(\d+)(/children)?", path):
            item = self.items.get(match[1])
            if not item:
                return httpx.Response(404, html="<html><body>404 Not Found</body></html>")
            return container(Metadata=item.get("children", []) if match[2] else [item])
        if path == "/status/sessions":
            return container(size=len(self.sessions), Metadata=self.sessions)
        if path == "/clients":
            return container(Server=self.clients)
        if path.startswith("/library/parts/"):
            return httpx.Response(200)
        if path == "/playQueues":
            keys = re.search(r"/library/metadata/([\d,]+)$", unquote_plus(q["uri"]))[1].split(",")
            keys = [k for k in dict.fromkeys(keys) if k in self.items]  # Like PMS: no duplicates, no errors
            if len(keys) > 1 or "library:///directory" in q["uri"]:
                keys = {"ok": keys, "reversed": keys[::-1], "empty": []}[self.bulk_queue]
            if not keys:
                return container(size=0, playQueueID=99)
            queue_id = str(len(self.queues) + 1)
            self.queues[queue_id] = keys
            return self.queue(queue_id, limit=50)
        if match := re.fullmatch(r"/playQueues/(\d+)", path):
            if request.method == "PUT":
                self.queues[match[1]].append(q["uri"].rsplit("/", 1)[1])
            return self.queue(match[1])
        if path.startswith("/player/playback/"):
            return httpx.Response(self.proxy_play)
        raise AssertionError(f"unexpected request {request.method} {path}")

    def queue(self, queue_id, limit=None):
        keys = self.queues[queue_id]
        return httpx.Response(200, json={"MediaContainer": {
            "playQueueID": int(queue_id), "playQueueTotalCount": len(keys),
            "Metadata": [{"ratingKey": k} for k in keys[:limit]],
        }})


@pytest.fixture
def plex(monkeypatch):
    fake = FakePlex()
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


def make(**overrides):
    return PlexClient(**{
        "base_url": f"http://{PMS}:32400/", "token": TOKEN, "player_ip": TV, "tv_device_name": "Living Room TV",
        **overrides,
    })


# --- Finding the TV ---------------------------------------------------------

async def test_other_players_are_never_used(plex):
    plex.tv_answers = False
    plex.sessions = [
        playing("phone", address="10.0.0.7", product="Plex for Android (Mobile)"),
        playing("other-tv", address="10.0.0.8"),
    ]
    plex.clients = [{"machineIdentifier": "browser", "name": "Chrome", "product": "Plex Web", "address": "10.0.0.9"}]
    assert await make().find_tv_session() is None
    assert await make(player_ip="", tv_device_name="").find_tv_session() is None


async def test_tv_that_is_off_is_not_hidden_by_a_made_up_session(plex):
    plex.tv_answers = False
    assert await make(player_machine_id=TV_ID).find_tv_session() is None


async def test_idle_tv_is_found_through_its_companion_port(plex):
    session = await make().find_tv_session()
    assert session["id"] == TV_ID and session["device_name"] == "Den & TV" and session["player_ip"] == TV
    assert not session["is_active"]


async def test_tv_that_answers_without_identity_is_usable(plex):
    plex.tv_id = ""
    client = make()
    session = await client.find_tv_session()
    assert session["id"]
    assert await client.play_on_session(session["id"], ["101"])
    assert "X-Plex-Target-Client-Identifier" not in plex.sent("/player/playback/playMedia")[0].headers


async def test_phone_at_the_tvs_old_address_is_rejected(plex):
    plex.tv_product = "Plex for Android (Mobile)"
    assert await make().find_tv_session() is None
    plex.sessions = [playing("phone", product="Plex for Android (Mobile)")]
    assert await make().find_tv_session() is None


async def test_match_order_id_then_address_then_name(plex):
    by_name = playing("by-name", address="10.0.0.8")
    by_name["Player"]["title"] = "Living Room TV (2)"
    plex.sessions = [by_name, playing("by-address"), playing("by-id", address="10.0.0.9")]
    assert (await make(player_machine_id="BY-ID").find_tv_session())["id"] == "by-id"
    assert (await make().find_tv_session())["id"] == "by-address"
    assert (await make(player_ip="").find_tv_session())["id"] == "by-name"


async def test_empty_names_match_nothing(plex):
    nameless = playing("nameless", address="10.0.0.8")
    nameless["Player"].update(title="", device="")
    plex.sessions = [nameless]
    plex.tv_answers = False
    assert await make(tv_device_name="").find_tv_session() is None
    assert await make().find_tv_session() is None


async def test_ambiguous_name_is_not_guessed(plex):
    plex.sessions = [playing("a", address="10.0.0.8"), playing("b", address="10.0.0.9")]
    assert await make(player_ip="", tv_device_name="TCL").find_tv_session() is None


async def test_wait_polls_until_the_player_answers(plex, slept):
    plex.tv_answers = False
    real_tv, tries = plex.tv, []

    def slow_start(request):
        tries.append(1)
        plex.tv_answers = len(tries) > 4
        return real_tv(request)

    plex.tv = slow_start
    session = await make().wait_for_tv_session(timeout=45, interval=2.5)
    assert session["id"] == TV_ID and slept == [2.5] * 4


async def test_wait_gives_up(plex, slept):
    plex.tv_answers = False
    assert await make().wait_for_tv_session(timeout=10, interval=3) is None
    assert slept == [3, 3, 3, 1]


async def test_listed_player_that_does_not_answer_is_accepted_late(plex, slept):
    plex.tv_answers = False
    plex.clients = [{"machineIdentifier": TV_ID, "name": "TCL", "product": "Plex for Android (TV)", "address": TV}]
    assert (await make().wait_for_tv_session(timeout=45, interval=2.5))["id"] == TV_ID
    assert 10 <= sum(slept) <= 15


# --- Playback ---------------------------------------------------------------

async def test_play_sends_an_exact_non_continuous_queue(plex):
    assert await make().play_on_session(TV_ID, ["103", "101", "102"])
    assert list(plex.queues.values()) == [["103", "101", "102"]]
    assert plex.sent("/playQueues")[0].url.params["continuous"] == "0"
    command = plex.sent("/player/playback/playMedia", TV)[0]
    q = command.url.params
    assert q["containerKey"] == "/playQueues/1?window=100&own=1" and q["key"] == "/library/metadata/103"
    assert (q["address"], q["port"], q["protocol"], q["machineIdentifier"]) == (PMS, "32400", "http", "server-id")
    assert q["token"] == "transient-token"
    assert command.headers["X-Plex-Target-Client-Identifier"] == TV_ID and "X-Plex-Token" not in command.headers
    assert not plex.sent("/player/playback/playMedia", PMS)


@pytest.mark.parametrize("bulk, ids", [
    ("reversed", ["101", "102", "103"]), ("empty", ["101", "102", "103"]), ("ok", ["101", "102", "101"]),
])
async def test_wrong_bulk_queue_is_rebuilt_item_by_item(plex, bulk, ids):
    plex.bulk_queue = bulk
    assert await make().play_on_session(TV_ID, ids)
    key = plex.sent("/player/playback/playMedia")[0].url.params["containerKey"]
    assert plex.queues[re.search(r"/playQueues/(\d+)", key)[1]] == ids


async def test_queue_that_stays_wrong_is_an_error(plex):
    plex.bulk_queue = "reversed"
    real = plex.pms

    def ignores_put(request):
        return httpx.Response(200, json={"MediaContainer": {}}) if request.method == "PUT" else real(request)

    plex.pms = ignores_put
    with pytest.raises(PlaybackError, match="right order"):
        await make().play_on_session(TV_ID, ["101", "102"])
    assert not plex.sent("/player/playback/playMedia")


async def test_long_queue_is_checked_beyond_the_first_window(plex):
    ids = [str(k) for k in range(1000, 1080)]
    plex.items = {k: {"ratingKey": k, "type": "episode", "title": k} for k in ids}
    assert await make().play_on_session(TV_ID, ids)
    assert len(plex.queues) == 1


async def test_queue_without_items_is_a_failure(plex):
    real = plex.pms

    def empty_queue(request):
        if request.url.path == "/playQueues":
            return httpx.Response(200, json={"MediaContainer": {"size": 0, "playQueueID": 7}})
        return real(request)

    plex.pms = empty_queue
    with pytest.raises(PlaybackError, match="play queue"):
        await make().play_on_session(TV_ID, ["101"])


@pytest.mark.parametrize("ids, reason", [
    ([], "nothing to play"),
    (["101", "999"], "1 of 2 items are no longer"),
    (["0123456789abcdef0123456789abcdef"], "no longer"),
])
async def test_unplayable_requests_send_nothing(plex, ids, reason):
    with pytest.raises(PlaybackError, match=reason):
        await make().play_on_session(TV_ID, ids)
    assert not plex.queues and not plex.sent("/player/playback/playMedia")


async def test_series_is_refused(plex):
    plex.items["101"]["type"] = "show"
    with pytest.raises(PlaybackError, match="Pick an episode"):
        await make().play_on_session(TV_ID, ["101"])


@pytest.mark.parametrize("direct", [
    httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.Response(500),
    httpx.Response(200, text='<Response code="404" status="Not Found"/>'),
])
async def test_falls_back_to_the_server_proxy(plex, direct):
    plex.tv_play = direct
    assert await make().play_on_session(TV_ID, ["101"])
    assert plex.sent("/player/playback/playMedia", PMS)[0].headers["X-Plex-Target-Client-Identifier"] == TV_ID


async def test_both_routes_failing_explains_why(plex):
    plex.tv_play, plex.proxy_play = httpx.ConnectError("refused"), 404
    with pytest.raises(PlaybackError) as error:
        await make().play_on_session(TV_ID, ["101"])
    assert "no answer from 10.0.0.50" in str(error.value) and "HTTP 404" in str(error.value)
    assert "token" not in str(error.value)


async def test_command_and_token_are_not_sent_to_a_different_device(plex):
    plex.tv_id, plex.proxy_play = "someone-elses-tv", 404
    with pytest.raises(PlaybackError, match="different Plex player"):
        await make().play_on_session(TV_ID, ["101"])
    assert not plex.sent("/player/playback/playMedia", TV)


async def test_command_follows_the_tv_to_its_current_address(plex):
    plex.clients = [{"machineIdentifier": TV_ID, "name": "TCL", "product": "Plex for Android (TV)", "address": TV}]
    assert await make(player_ip="10.0.0.99").play_on_session(TV_ID, ["101"])
    assert plex.sent("/player/playback/playMedia", TV)


async def test_command_ids_increase_across_clients(plex):
    for _ in range(3):
        await make().play_on_session(TV_ID, ["101"])
        await make().stop_session(TV_ID)
    sent = [int(r.url.params["commandID"]) for r in plex.log if r.url.path.startswith("/player/playback/")]
    assert len(sent) == 6 and sent == sorted(set(sent)) and max(sent) < 2**31


async def test_server_down_is_a_playback_error(plex):
    plex.down = httpx.ConnectError
    with pytest.raises(PlaybackError, match="Could not connect to Plex"):
        await make().play_on_session(TV_ID, ["101"])


async def test_stop(plex):
    assert await make().stop_session(TV_ID)
    assert plex.paths(TV)[-1] == "/player/playback/stop"
    plex.tv_play = httpx.ConnectError("off")
    assert await make().stop_session(TV_ID)
    assert plex.paths(PMS)[-1] == "/player/playback/stop"
    plex.down = httpx.ConnectError
    assert await make().stop_session(TV_ID) is False


# --- Tracks -----------------------------------------------------------------

def with_streams(*streams):
    return [{"Part": [{"id": 5, "Stream": list(streams)}]}]


async def set_tracks(plex, streams, **prefs):
    plex.items["101"]["Media"] = with_streams(*streams)
    assert await make().play_on_session(TV_ID, ["101"], **prefs)
    puts = plex.sent("/library/parts/5")
    return dict(puts[0].url.params) if puts else None


ENG = {"id": 1, "streamType": 2, "language": "English", "languageCode": "eng"}
JPN = {"id": 2, "streamType": 2, "language": "日本語", "languageCode": "jpn"}
UNKNOWN = {"id": 3, "streamType": 2}
SUB_FORCED = {"id": 10, "streamType": 3, "languageCode": "eng", "forced": True}
SUB_ENG = {"id": 11, "streamType": 3, "languageCode": "eng"}
SUB_HEB = {"id": 12, "streamType": 3, "languageCode": "heb", "default": True}


@pytest.mark.parametrize("streams, prefs, expected", [
    ([UNKNOWN, ENG, JPN], {"audio_language": "jpn"}, {"audioStreamID": "2"}),
    ([UNKNOWN, ENG, JPN], {"audio_language": "Japanese"}, {"audioStreamID": "2"}),
    ([UNKNOWN, ENG], {"audio_language": "fre"}, None),
    ([SUB_ENG], {"subtitle_enabled": False}, {"subtitleStreamID": "0"}),
    ([SUB_FORCED, SUB_ENG], {"subtitle_enabled": True, "subtitle_language": "en"}, {"subtitleStreamID": "11"}),
    ([SUB_FORCED, SUB_ENG, SUB_HEB], {"subtitle_enabled": True}, {"subtitleStreamID": "12"}),
    ([SUB_FORCED, SUB_ENG], {"subtitle_enabled": True}, {"subtitleStreamID": "11"}),
    ([ENG], {"subtitle_enabled": True}, None),
])
async def test_track_choice(plex, streams, prefs, expected):
    assert await set_tracks(plex, streams, **prefs) == expected


async def test_tracks_are_set_on_every_item(plex):
    ids = [str(k) for k in range(101, 109)]
    for n, key in enumerate(ids, start=1):
        plex.items[key]["Media"] = [{"Part": [{"id": n, "Stream": [JPN]}]}]
    await make().play_on_session(TV_ID, ids, audio_language="jpn")
    assert len([p for p in plex.paths(PMS) if p.startswith("/library/parts/")]) == len(ids)


async def test_track_failure_does_not_stop_playback(plex):
    real = plex.pms
    plex.pms = lambda r: httpx.Response(500) if "/parts/" in r.url.path else real(r)
    assert await set_tracks(plex, [JPN], audio_language="jpn")


# --- Playback state ---------------------------------------------------------

async def test_state_of_the_tv_only(plex):
    plex.sessions = [playing("phone", key="105", address="10.0.0.7"), playing(key="101", grandparentTitle="Show")]
    state = await make().get_playback_state(TV_ID)
    assert (state.state, state.item_id, state.title) == ("playing", "101", "Show - Item 101")
    assert (state.position_seconds, state.duration_seconds, state.session_id) == (60, 7200, TV_ID)


async def test_state_idle_when_only_others_play(plex):
    plex.sessions = [playing("phone", address="10.0.0.7", product="Plex Web")]
    assert (await make().get_playback_state(TV_ID)).state == "idle"
    plex.sessions = []
    assert (await make().get_playback_state(TV_ID)).state == "idle"


@pytest.mark.parametrize("player, expected", [
    ("playing", "playing"), ("buffering", "buffering"), ("paused", "paused"), ("stopped", "idle"),
])
async def test_state_vocabulary(plex, player, expected):
    plex.sessions = [playing(state=player)]
    assert (await make().get_playback_state(TV_ID)).state == expected


async def test_state_prefers_the_running_item_during_a_change(plex):
    plex.sessions = [playing(state="stopped", key="101"), playing(state="playing", key="102")]
    assert (await make().get_playback_state(TV_ID)).item_id == "102"


async def test_state_of_an_unidentified_player_is_found_by_address(plex):
    plex.sessions = [playing("real-id")]
    state = await make().get_playback_state("tv-plex-player")
    assert (state.state, state.session_id) == ("playing", "real-id")


@pytest.mark.parametrize("down", [httpx.ConnectError, httpx.ReadTimeout, 500, 401, 200])
async def test_state_unknown_when_the_server_cannot_say(plex, down):
    plex.down = down  # 200 is an HTML page
    assert (await make().get_playback_state(TV_ID)).state == "unknown"


# --- Library ----------------------------------------------------------------

def movie(key, title, **extra):
    return {"ratingKey": key, "type": "movie", "title": title, "duration": 5_400_000, **extra}


async def test_runtime_marks_missing_and_unknown(plex):
    del plex.items["102"]["duration"]
    ids = ["101", "102", "999", "0123456789abcdef0123456789abcdef", "../../identity"]
    assert await make().get_items_runtime(ids) == {"101": 7200, "102": None}
    assert "/identity" not in plex.paths()


@pytest.mark.parametrize("down", [httpx.ConnectError, httpx.ReadTimeout, 500, 401])
async def test_library_failures_are_not_empty_results(plex, down):
    plex.down = down
    client = make()
    for call in (client.search_media(), client.search_media("x"), client.get_seasons("1"),
                 client.get_episodes("1", "2"), client.get_sessions(), client.get_items_runtime(["101"])):
        with pytest.raises(ProviderError):
            await call
    assert (await client.test_connection())["connected"] is False
    assert await client.list_tv_candidates() == []
    assert await client.find_tv_session()  # The TV itself still answers


async def test_browse_pages_through_everything_sorted_by_name(plex):
    plex.section_items["1"] = [movie(str(n), f"Film {n:04}") for n in range(450)][::-1]
    plex.section_items["2"] = [{"ratingKey": "9000", "type": "show", "title": "film 0002a"}]
    results = await make().search_media()
    names = [r["name"] for r in results]
    assert len(results) == 451 and names == sorted(names, key=str.casefold)
    assert results[0] == {"id": "0", "name": "Film 0000", "type": "Movie", "year": None, "overview": "",
                          "runtime_minutes": 90, "image_tag": None, "genres": []}
    assert len(await make().search_media(limit=10)) == 10


async def test_text_search_respects_media_type_and_adds_fuzzy_matches(plex):
    plex.section_items["1"] = [movie("1", "Spider-Man"), movie("2", "The Spider"), movie("3", "Other")]
    plex.section_items["2"] = [{"ratingKey": "4", "type": "show", "title": "Spider Show"}]
    plex.hubs = [
        {"type": "movie", "Metadata": [movie("1", "Spider-Man", librarySectionID=1)]},
        {"type": "show", "Metadata": [{"ratingKey": "4", "type": "show", "title": "Spider Show", "librarySectionID": 2}]},
        {"type": "actor", "Directory": [{"tag": "Spider"}]},
    ]
    assert [r["id"] for r in await make().search_media("spider ", "Movie")] == ["1", "2"]
    assert [r["id"] for r in await make().search_media("spider man", "Movie")] == ["1"]
    assert [r["id"] for r in await make().search_media("spider", "Series")] == ["4"]


async def test_anime_is_a_library_or_a_genre(plex):
    plex.sections.append({"key": "3", "title": "Anime Movies", "type": "movie"})
    plex.section_items = {
        "1": [movie("1", "Akira", genre_id="77"), movie("2", "Heat")], "2": [], "3": [movie("3", "Zeta")],
    }
    plex.genres = {"1": [{"key": "77", "title": "Anime"}], "2": [{"key": "5", "title": "Drama"}], "3": []}
    results = await make().search_media(category="anime")
    assert [r["id"] for r in results] == ["1", "3"] and all(r["genres"] == ["Anime"] for r in results)


async def test_seasons_and_episodes(plex):
    plex.items["200"] = {"children": [
        {"title": "All episodes"}, {"ratingKey": 201, "type": "season", "title": "Season 1", "index": 1}]}
    plex.items["201"] = {"children": [
        {"ratingKey": 202, "type": "episode", "title": "Pilot", "index": 1, "parentIndex": 1, "duration": 1_500_000}]}
    assert [s["id"] for s in await make().get_seasons("200")] == ["201"]
    assert (await make().get_episodes("200", "201"))[0]["runtime_minutes"] == 25
    with pytest.raises(ProviderError):
        await make().get_seasons("../../identity")


async def test_connection_test(plex):
    result = await make().test_connection()
    assert result["connected"] and [lib["title"] for lib in result["libraries"]] == ["Movies", "TV"]
    assert not (await make(token="").test_connection())["connected"]


async def test_tv_candidates(plex):
    plex.sessions = [
        playing(address="::ffff:10.0.0.50"), playing("phone", address="10.0.0.7", product="Plex for iOS"),
        playing("remote", address="8.8.8.8"),
    ]
    assert await make().list_tv_candidates() == [
        {"name": "TCL Smart TV Pro", "ip": TV, "client": "Plex for Android (TV)"}]


# --- Secrets ----------------------------------------------------------------

@pytest.mark.parametrize("tag", [
    None, "/library/metadata/5/thumb/17000?X-Plex-Token=1", "/library/metadata/5/children", "/accounts",
    "http://evil.example/x.png", "/library/metadata/../../accounts/1/thumb/1", "//evil/library/metadata/5/thumb/1",
])
def test_image_url_only_serves_artwork(tag):
    url = httpx.URL(make().get_image_url("101", tag))
    assert url.path == "/photo/:/transcode" and url.host == PMS
    assert url.params["url"] == "/library/metadata/101/thumb"


def test_image_url_is_bounded_and_carries_no_token():
    client = make()
    url = client.get_image_url("101", "/library/metadata/5/thumb/17000", max_width=99999)
    assert httpx.URL(url).params["url"] == "/library/metadata/5/thumb/17000"
    assert httpx.URL(url).params["width"] == "1000"
    assert TOKEN not in url and client.get_image_headers()["X-Plex-Token"] == TOKEN
    with pytest.raises(ProviderError):
        client.get_image_url("../../accounts")


async def test_tokens_stay_out_of_urls_and_logs(plex, caplog):
    caplog.set_level(logging.DEBUG)
    client = make()
    plex.tv_play = httpx.ConnectError("x")
    await client.search_media("a")
    await client.play_on_session(TV_ID, ["101"], audio_language="eng")
    await client.stop_session(TV_ID)
    assert "secret-token" not in caplog.text and "transient-token" not in caplog.text
    assert not [r for r in plex.log if TOKEN in str(r.url)]
    assert {r.url.path for r in plex.log if "transient-token" in str(r.url)} == {"/player/playback/playMedia"}


def test_httpx_request_logging_is_off():
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


# --- Factory ----------------------------------------------------------------

@pytest.mark.parametrize("cfg, expected", [
    ({"tv_type": "android", "tv_ip": "10.0.0.1", "samsung_tv_ip": "10.0.0.2"}, "10.0.0.1"),
    ({"tv_type": "samsung", "tv_ip": "10.0.0.1", "samsung_tv_ip": "10.0.0.2"}, "10.0.0.2"),
    ({"tv_type": "samsung", "tv_ip": "10.0.0.1", "samsung_tv_ip": ""}, ""),
    ({"tv_ip": "10.0.0.1", "plex_player_ip": "10.0.0.3"}, "10.0.0.3"),
])
def test_player_address_comes_from_the_active_tv(cfg, expected):
    assert get_media_provider({"media_provider": "plex", **cfg}).player_ip == expected
