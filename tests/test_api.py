"""api/: the HTTP endpoints through FastAPI's TestClient, on a scratch database: filters, pagination,
input limits, /api/health, the audio endpoint, and the live feed's Python filter agreeing with the SQL one."""
import datetime as dt
import os
from urllib.parse import quote

import pytest
from conftest import add_call, add_talkgroups
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tacn_scanner.api import routes
from tacn_scanner.api.app import create_app
from tacn_scanner.api.feed import Feed
from tacn_scanner.api.filters import MAX_LIST, MAX_Q, StreamFilters
from tacn_scanner.api.schemas import audio_url
from tacn_scanner.db.engine import make_engine
from tacn_scanner.db.models import Transmission
from tacn_scanner.settings import DATA_DIR


@pytest.fixture
def api_env(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path}/api.db")
    media = tmp_path / "media"
    media.mkdir()
    yield eng, media
    eng.dispose()


@pytest.fixture
def client(api_env):
    return TestClient(create_app(*api_env))  # no `with`: the lifespan (the feed's polling task) isn't needed here


TALKGROUPS = [(1027, "CPD A", "Chattanooga PD", "law"), (1029, "CPD B", "Chattanooga PD", "law"),
              (1061, "CFD", "Chattanooga Fire", "fire"), (1165, "EMS", "HC EMS", "ems"), (1401, "UTC", None, None)]


@pytest.fixture
def sample(api_env):
    """Calls on several talkgroups; transmission ids follow the order of the list."""
    eng, _ = api_env
    add_talkgroups(eng, TALKGROUPS)
    ids = {}
    ids["a"] = add_call(eng, 1027, 1000.0, [(0.0, 101, "Adam copy"), (2.0, 202, "10-4 en route")], transcribed_at=5000.0)
    ids["b"] = add_call(eng, 1061, 1010.0, [(0.0, 303, "Engine 1 100% involved"), (1.0, 303, "")], emergency=True)
    ids["c"] = add_call(eng, 1165, 1020.0, [(0.0, 404, "Medic_5 en route")], transcribed_at=5002.0)
    ids["d"] = add_call(eng, 1401, 1030.0, [(0.0, 101, "UTC unit ADAM")], transcribed_at=5003.0)
    ids["e"] = add_call(eng, 1029, 1040.0, [(0.0, 505, "Baker clear")], transcribed_at=5004.0)
    return ids


def texts(r):
    assert r.status_code == 200, r.text
    return [i["text"] for i in r.json()["items"]]


# ---------------------------------------------------------------- lists and filters

def test_transmissions_newest_first_without_empty_ones(client, sample):
    r = client.get("/api/transmissions")
    assert texts(r) == ["Baker clear", "UTC unit ADAM", "Medic_5 en route", "Engine 1 100% involved",
                        "10-4 en route", "Adam copy"]
    body = r.json()
    assert body["next_offset"] is None and body["last_id"] == 7
    item = body["items"][0]
    assert item["words"] is None and item["audio_url"] == f"/api/calls/{sample['e']}/audio"
    assert (item["tgid"], item["talkgroup"], item["agency"], item["category"], item["rid"]) == (
        1029, "CPD B", "Chattanooga PD", "law", 505)
    assert item["ts"] == 1040.0 and item["time"] == dt.datetime.fromtimestamp(1040).astimezone().isoformat(
        timespec="milliseconds")
    assert len(client.get("/api/transmissions?empty=true").json()["items"]) == 7
    assert client.get("/api/transmissions?words=true").json()["items"][0]["words"] == [["Baker", 0.9], ["clear", 0.9]]
    assert texts(client.get("/api/transmissions?order=asc&limit=2")) == ["Adam copy", "10-4 en route"]


@pytest.mark.parametrize(("query", "expected"), [
    ("tgid=1027", ["10-4 en route", "Adam copy"]),
    ("tgid=1027&tgid=1061", ["Engine 1 100% involved", "10-4 en route", "Adam copy"]),        # repeat: OR
    ("category=FIRE&category=Ems", ["Medic_5 en route", "Engine 1 100% involved"]),           # any case
    ("agency=chattanooga%20pd", ["Baker clear", "10-4 en route", "Adam copy"]),
    ("agency=Chattanooga%20PD&category=fire", []),                                            # AND across
    ("category=law&rid=505", ["Baker clear"]),
    ("rid=101", ["UTC unit ADAM", "Adam copy"]),
    ("q=adam", ["UTC unit ADAM", "Adam copy"]),                                               # ignoring case
    ("q=en%20route&tgid=1165", ["Medic_5 en route"]),
    ("q=%25", ["Engine 1 100% involved"]),                                                    # % is literal
    ("q=_", ["Medic_5 en route"]),                                                            # _ is literal
    ("q=0%25%20i", ["Engine 1 100% involved"]),
    ("q=%5C", []),                                                                            # backslash
    ("since=1010&until=1030", ["Medic_5 en route", "Engine 1 100% involved"]),                # [since, until)
    ("since=1970-01-01T00:16:50Z", ["Baker clear", "UTC unit ADAM", "Medic_5 en route", "Engine 1 100% involved"]),
    ("until=1002", ["Adam copy"]),
])
def test_transmission_filters(client, sample, query, expected):
    assert texts(client.get(f"/api/transmissions?{query}")) == expected


def test_since_without_a_timezone_is_the_servers(client, sample):
    local = dt.datetime.fromtimestamp(1020).replace(tzinfo=None).isoformat()
    assert texts(client.get(f"/api/transmissions?since={local}&until=1030")) == ["Medic_5 en route"]


def test_calls(client, sample):
    r = client.get("/api/calls")
    assert r.status_code == 200
    items = r.json()["items"]
    assert [c["id"] for c in items] == [sample[k] for k in "edcba"]
    assert items[0]["transmissions"] is None and items[0]["meta"] is None
    assert [c["id"] for c in client.get("/api/calls?emergency=true").json()["items"]] == [sample["b"]]
    assert [c["id"] for c in client.get("/api/calls?emergency=false&category=fire").json()["items"]] == []
    assert [c["id"] for c in client.get("/api/calls?rid=202").json()["items"]] == [sample["a"]]   # any transmission
    assert [c["id"] for c in client.get("/api/calls?q=involved").json()["items"]] == [sample["b"]]
    full = client.get("/api/calls?tgid=1061&transmissions=true").json()["items"][0]
    assert [t["text"] for t in full["transmissions"]] == ["Engine 1 100% involved", ""]   # empty ones included
    assert full["transmissions"][0]["words"] is None
    words = client.get("/api/calls?tgid=1061&transmissions=true&words=true").json()["items"][0]
    assert words["transmissions"][0]["words"][0] == ["Engine", 0.9]


def test_call_detail(client, sample, api_env):
    eng, _ = api_env
    cid = add_call(eng, 1027, 2000.0, [(0.0, 1, "x")], meta={"talkgroup": 1027, "freqList": []})
    r = client.get(f"/api/calls/{cid}")
    assert r.status_code == 200
    body = r.json()
    assert body["meta"] is None and body["transmissions"][0]["words"] == [["x", 0.9]]
    assert client.get(f"/api/calls/{cid}?meta=true").json()["meta"] == {"talkgroup": 1027, "freqList": []}
    assert client.get("/api/calls/999999").status_code == 404
    assert client.get("/api/calls/abc").status_code == 422


def test_talkgroups(client, sample):
    assert [t["tgid"] for t in client.get("/api/talkgroups").json()] == [1027, 1029, 1061, 1165, 1401]
    assert [t["tgid"] for t in client.get("/api/talkgroups?category=LAW").json()] == [1027, 1029]
    assert [t["tgid"] for t in client.get("/api/talkgroups?agency=hc%20ems&agency=Chattanooga%20Fire").json()] == [
        1061, 1165]
    assert client.get("/api/talkgroups?category=law").json()[0] == {
        "tgid": 1027, "name": "CPD A", "agency": "Chattanooga PD", "category": "law"}


# ---------------------------------------------------------------- pagination

@pytest.fixture
def ties(api_env):
    """12 transmissions, 8 of them at the same second (as imported calls often are)."""
    eng, _ = api_env
    add_talkgroups(eng, TALKGROUPS)
    for i in range(4):
        add_call(eng, 1027, 900.0 + i, [(0.0, 1, f"early {i}")])
    for i in range(4):
        add_call(eng, 1027, 1000.0, [(0.0, 1, f"tie {2 * i}"), (0.0, 2, f"tie {2 * i + 1}")])
    return eng


def test_offset_pagination(client, ties):
    seen, offset = [], 0
    while offset is not None:
        body = client.get(f"/api/transmissions?limit=5&offset={offset}").json()
        seen += [i["id"] for i in body["items"]]
        offset = body["next_offset"]
    assert seen == list(range(12, 0, -1))


def test_keyset_pagination_doesnt_skip_or_repeat_ties(client, ties):
    body = client.get("/api/transmissions?limit=3").json()
    seen = [i["id"] for i in body["items"]]
    while body["next_offset"] is not None:
        last = body["items"][-1]
        body = client.get(f"/api/transmissions?limit=3&before_time={last['ts']}&before_id={last['id']}").json()
        seen += [i["id"] for i in body["items"]]
    assert seen == list(range(12, 0, -1))
    # `until` with the tie's time skips all of them: why the UI pages with before_time/before_id.
    assert client.get("/api/transmissions?until=1000").json()["items"][0]["text"] == "early 3"


def test_keyset_pagination_on_calls(client, ties):
    ids = [c["id"] for c in client.get("/api/calls?limit=100").json()["items"]]
    page = client.get(f"/api/calls?limit=2&before_time=1000&before_id={ids[1]}").json()["items"]
    assert [c["id"] for c in page] == ids[2:4]


def test_forward_keyset_pagination_doesnt_skip_or_repeat_ties(client, ties):
    body = client.get("/api/transmissions?order=asc&limit=3").json()
    seen = [i["id"] for i in body["items"]]
    while body["next_offset"] is not None:
        last = body["items"][-1]
        body = client.get(f"/api/transmissions?order=asc&limit=3&after_time={last['ts']}&after_id={last['id']}").json()
        seen += [i["id"] for i in body["items"]]
    assert seen == list(range(1, 13))
    last = body["items"][-1]
    assert client.get(f"/api/transmissions?order=asc&after_time={last['ts']}&after_id={last['id']}").json()["items"] == []


def test_forward_keyset_pagination_takes_times_as_returned(client, api_env):
    eng, _ = api_env
    add_talkgroups(eng, TALKGROUPS)
    for i in range(3):
        add_call(eng, 1027, 1794173976.881, [(0.1 * k, 1, f"call {i} tx {k}") for k in range(3)])
    items = client.get("/api/transmissions?order=asc").json()["items"]
    for n, t in enumerate(items):
        r = client.get("/api/transmissions", params={"order": "asc", "after_time": t["ts"], "after_id": t["id"]})
        assert [i["id"] for i in r.json()["items"]] == [i["id"] for i in items[n + 1:]]


def test_forward_keyset_pagination_on_calls(client, ties):
    ids = [c["id"] for c in client.get("/api/calls?order=asc").json()["items"]]
    page = client.get(f"/api/calls?order=asc&limit=2&after_time=1000&after_id={ids[4]}").json()["items"]
    assert [c["id"] for c in page] == ids[5:7]


# ---------------------------------------------------------------- input limits

@pytest.mark.parametrize("query", [
    "limit=0", "limit=1001", "offset=-1", "order=up",
    "q=" + "x" * (MAX_Q + 1),
    "&".join(["tgid=1"] * (MAX_LIST + 1)),
    "&".join(["category=law"] * (MAX_LIST + 1)),
    "before_time=1000", "before_id=5", "before_time=1000&before_id=5&order=asc",
    "after_time=1000&order=asc", "after_id=5&order=asc", "after_time=1000&after_id=5", "after_time=1000&after_id=5&order=desc",
    "after_time=1000&after_id=5&order=asc&before_time=2000&before_id=9",
    "after_time=1000&after_id=5&before_time=2000&before_id=9",
    "tgid=abc", "since=yesterday",
])
def test_bad_parameters_get_422(client, query):
    assert client.get(f"/api/transmissions?{query}").status_code == 422
    assert client.get(f"/api/calls?{query}").status_code == 422


def test_limits_at_their_maximum_are_accepted(client, sample):
    assert client.get("/api/transmissions?limit=1000&q=" + "x" * MAX_Q).status_code == 200
    assert client.get("/api/transmissions?" + "&".join(["tgid=1"] * MAX_LIST)).status_code == 200
    assert client.get("/api/talkgroups?" + "&".join(["agency=x"] * (MAX_LIST + 1))).status_code == 422
    assert client.get("/api/stream?q=" + "x" * (MAX_Q + 1)).status_code == 422


# ---------------------------------------------------------------- health

def test_health(client, api_env, monkeypatch):
    eng, _ = api_env
    assert client.get("/api/health").json() == {"status": "ok", "latest_transcription": None}
    add_call(eng, 1027, 1.0, [(0.0, 1, "a")], transcribed_at=5000.0)
    add_call(eng, 1027, 2.0, [(0.0, 1, "b")], transcribed_at=6000.0)
    for i in range(3):  # imported calls (no transcribed_at) on top
        add_call(eng, 1027, 3.0 + i, [(0.0, 1, "imported")])
    expected = dt.datetime.fromtimestamp(6000.0).astimezone().isoformat(timespec="milliseconds")
    assert client.get("/api/health").json() == {"status": "ok", "latest_transcription": expected}
    monkeypatch.setattr(routes, "HEALTH_SCAN", 3)     # not among the newest 3 calls: null, not a full scan
    assert client.get("/api/health").json()["latest_transcription"] is None
    monkeypatch.setattr(routes, "HEALTH_SCAN", 4)
    assert client.get("/api/health").json()["latest_transcription"] == expected


# ---------------------------------------------------------------- audio

def test_audio_with_ranges(client, api_env):
    eng, media = api_env
    (media / "tacn").mkdir()
    data = bytes(range(256)) * 4
    (media / "tacn" / "a.wav").write_bytes(data)
    cid = add_call(eng, 1027, 1.0, [(0.0, 1, "a")], json_path="tacn/a.json", audio_path="tacn/a.wav")
    r = client.get(f"/api/calls/{cid}/audio")
    assert r.status_code == 200 and r.content == data
    assert r.headers["content-type"] == "audio/wav" and r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-disposition"].startswith("inline")
    r = client.get(f"/api/calls/{cid}/audio", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and r.content == data[10:20]
    assert r.headers["content-range"] == f"bytes 10-19/{len(data)}"


def test_audio_missing_or_outside_media(client, api_env, tmp_path):
    eng, _ = api_env
    (tmp_path / "secret.wav").write_bytes(b"secret")
    (tmp_path / "media-evil").mkdir()
    (tmp_path / "media-evil" / "x.wav").write_bytes(b"sibling")
    for i, path in enumerate(["tacn/missing.wav", "../secret.wav", "tacn/../../secret.wav", str(tmp_path / "secret.wav"),
                              "../media-evil/x.wav", ".", ""]):
        cid = add_call(eng, 1027, 1.0, [(0.0, 1, "a")], json_path=f"x{i}.json", audio_path=path)
        assert client.get(f"/api/calls/{cid}/audio").status_code == 404, path
    assert client.get("/api/calls/424242/audio").status_code == 404


def test_audio_through_a_symlink_in_media_is_served(client, api_env, tmp_path):
    # media/ may be a tree of symlinks to elsewhere: the check is on the normalized path, not realpath.
    eng, media = api_env
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "c.wav").write_bytes(b"RIFF")
    os.symlink(elsewhere, media / "tacn")
    cid = add_call(eng, 1027, 1.0, [(0.0, 1, "a")], json_path="tacn/c.json", audio_path="tacn/c.wav")
    assert client.get(f"/api/calls/{cid}/audio").content == b"RIFF"


def test_audio_url_is_the_audio_routes(client):
    # audio_url() spells the path out: the feed builds items with no app to ask.
    assert audio_url(7) == client.app.url_path_for("call_audio", call_id=7)


def test_create_app_defaults_come_from_the_environment(tmp_path, monkeypatch):
    # How uvicorn --factory calls it. The other tests pass the engine and the media directory in.
    monkeypatch.setenv("SCANNER_DB_URL", f"sqlite:///{tmp_path}/env.db")
    monkeypatch.setenv("SCANNER_MEDIA_DIR", str(tmp_path / "recordings"))
    app = create_app()
    assert app.state.engine.url.database == f"{tmp_path}/env.db" and (tmp_path / "env.db").exists()
    assert app.state.media_dir == str(tmp_path / "recordings")
    app.state.engine.dispose()
    monkeypatch.delenv("SCANNER_MEDIA_DIR")
    app = create_app()
    assert app.state.media_dir == os.path.join(DATA_DIR, "media")
    app.state.engine.dispose()


# ---------------------------------------------------------------- the web UI

def test_web_ui_is_served_at_the_root(client):
    r = client.get("/")
    assert r.status_code == 200 and "Content-Security-Policy" in r.text
    assert client.get("/app.js").status_code == 200
    assert client.get("/api/nope").status_code == 404


# ---------------------------------------------------------------- StreamFilters vs Filters

FILTER_CASES = [
    {}, {"tgid": [1027]}, {"tgid": [1027, 1061]}, {"category": ["LAW"]}, {"category": ["fire", "ems"]},
    {"agency": ["chattanooga pd"]}, {"agency": ["Chattanooga PD"], "category": ["fire"]}, {"rid": [101]},
    {"rid": [101, 303], "category": ["law"]}, {"q": "ADAM"}, {"q": "%"}, {"q": "_"}, {"q": "en route"},
    {"q": "en route", "agency": ["HC EMS"]}, {"category": ["none"]}, {"tgid": [1401], "q": "unit"},
]


@pytest.mark.parametrize("case", FILTER_CASES)
def test_stream_filters_match_agrees_with_the_list_filters(client, api_env, sample, case):
    query = "&".join(f"{k}={quote(str(v))}" for k, vs in case.items() for v in (vs if isinstance(vs, list) else [vs]))
    listed = {i["id"] for i in client.get(f"/api/transmissions?empty=true&limit=1000&{query}").json()["items"]
              if i["text"]}
    f = StreamFilters(**case)
    streamed = {t.id for t in Feed(api_env[0]).fetch(0) if f.match(t)}
    assert streamed == listed


def test_list_filters_include_empty_transmissions_only_on_request(client, api_env, sample):
    with Session(api_env[0]) as s:
        assert s.get(Transmission, 4).text == ""
    assert 4 in {i["id"] for i in client.get("/api/transmissions?empty=true").json()["items"]}
    assert not StreamFilters().match(Feed(api_env[0]).fetch(3, 4)[0])  # the feed never sends empty ones


def test_robots_txt_disallows_everything(client):
    r = client.get("/robots.txt")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text == "User-agent: *\nDisallow: /\n"
