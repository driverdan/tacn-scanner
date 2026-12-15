"""The live feed: follow() and Feed.step() driven directly with asyncio (no sleeping, no polling task), then
/api/stream's events and /api/ws end to end through the TestClient with the poll interval shortened."""
import asyncio
import contextlib
import json

import pytest
from conftest import add_call, add_talkgroups
from fastapi.testclient import TestClient
from sqlalchemy import delete, text
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

from tacn_scanner.api import feed as feed_module
from tacn_scanner.api.app import create_app
from tacn_scanner.api.feed import follow
from tacn_scanner.api.filters import MAX_LIST, MAX_NAME, MAX_Q, StreamFilters
from tacn_scanner.api.live import stream
from tacn_scanner.db.engine import make_engine
from tacn_scanner.db.models import Call

TALKGROUPS = [(1027, "CPD A", "Chattanooga PD", "law"), (1061, "CFD", "Chattanooga Fire", "fire")]


@pytest.fixture
def eng(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/feed.db")
    add_talkgroups(e, TALKGROUPS)
    yield e
    e.dispose()


@pytest.fixture
def app(eng):
    return create_app(eng)


def law(e, n, start=1000.0):
    """n law transmissions, one call each."""
    for i in range(n):
        add_call(e, 1027, start + i, [(0.0, 100 + i, f"law {i}")])


def fire(e, txt="fire", start=2000.0):
    add_call(e, 1061, start, [(0.0, 7, txt)])


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


async def until_ready(agen):
    out = []
    while True:
        kind, x = await agen.__anext__()
        out.append((kind, x.id if kind == "transmission" else x))
        if kind == "ready":
            return out


def everything():
    return StreamFilters()


# ---------------------------------------------------------------- follow()

def test_follow_without_after_is_ready_at_the_feeds_position(eng, app):
    law(eng, 3)

    async def go():
        await app.state.feed.step()
        agen = follow(app.state.feed, everything())
        assert await until_ready(agen) == [("ready", 3)]
        assert len(app.state.feed.subscribers) == 1
        await agen.aclose()
        assert app.state.feed.subscribers == set()
    run(go())


def test_follow_replays_matching_transmissions_after_after(eng, app):
    law(eng, 3)
    fire(eng)
    law(eng, 2, start=3000.0)

    async def go():
        await app.state.feed.step()
        agen = follow(app.state.feed, StreamFilters(category=["law"]), after=2)
        assert await until_ready(agen) == [("transmission", 3), ("transmission", 5), ("transmission", 6), ("ready", 6)]
        await agen.aclose()
    run(go())


def test_follow_then_passes_new_transmissions_only(eng, app, monkeypatch):
    monkeypatch.setattr(feed_module, "KEEPALIVE_S", 0.01)
    law(eng, 2)

    async def go():
        await app.state.feed.step()
        agen = follow(app.state.feed, StreamFilters(category=["law"]))
        await until_ready(agen)
        fire(eng)
        law(eng, 1, start=5000.0)
        await app.state.feed.step()
        kind, t = await agen.__anext__()
        assert (kind, t.id, t.text) == ("transmission", 4, "law 0")
        fire(eng, start=6000.0)
        await app.state.feed.step()
        # Nothing matching arrives: a keepalive with the highest id looked at, so a resume skips it.
        assert await agen.__anext__() == ("position", 5)
        await agen.aclose()
    run(go())


def test_follow_gap_when_after_is_too_far_back(eng, app, monkeypatch):
    monkeypatch.setattr(feed_module, "CATCHUP_MAX", 2)
    law(eng, 5)

    async def go():
        await app.state.feed.step()
        agen = follow(app.state.feed, everything(), after=0)
        assert await until_ready(agen) == [("gap", None), ("transmission", 4), ("transmission", 5), ("ready", 5)]
        await agen.aclose()
    run(go())


def test_follow_after_above_the_feeds_position_but_in_the_database(eng, app):
    # The client read last_id from /api/transmissions after rows the feed hasn't polled yet: it has
    # those rows, so only what follows is passed on, and there is no gap.
    law(eng, 3)

    async def go():
        await app.state.feed.step()
        law(eng, 2, start=2000.0)                  # ids 4, 5: in the database, not yet polled
        agen = follow(app.state.feed, everything(), after=5)
        assert await until_ready(agen) == [("ready", 5)]
        law(eng, 1, start=3000.0)                  # id 6
        await app.state.feed.step()                      # offers 4, 5 and 6
        kind, t = await agen.__anext__()
        assert (kind, t.id) == ("transmission", 6)
        await agen.aclose()
    run(go())


def test_follow_after_above_everything_in_the_database_is_a_replaced_database(eng, app):
    law(eng, 3)

    async def go():
        await app.state.feed.step()
        agen = follow(app.state.feed, everything(), after=100)
        # gap, and a ready *below* after: the client must resume from it as is.
        assert await until_ready(agen) == [("gap", None), ("ready", 3)]
        await agen.aclose()
    run(go())


def test_feed_step_ends_streams_when_ids_go_back(eng, app):
    law(eng, 6)

    async def go():
        await app.state.feed.step()
        agen = follow(app.state.feed, everything())
        await until_ready(agen)
        with Session(eng) as s, s.begin():         # the database replaced by an older copy
            s.execute(delete(Call).where(Call.id > 2))
            s.execute(text("UPDATE sqlite_sequence SET seq = 2"))
        law(eng, 1, start=9000.0)                  # id 3 again
        await app.state.feed.step()                      # without recheck: nothing noticed
        assert app.state.feed.last_id == 6
        await app.state.feed.step(recheck=True)
        assert app.state.feed.last_id == 3
        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()
        assert app.state.feed.subscribers == set()
        # The client resumes from the last id it had: gap (reload), and the new top to go on from.
        again = follow(app.state.feed, everything(), after=6)
        assert await until_ready(again) == [("gap", None), ("ready", 3)]
        law(eng, 1, start=9500.0)
        await app.state.feed.step(recheck=True)
        kind, t = await again.__anext__()
        assert (kind, t.id) == ("transmission", 4)
        await again.aclose()
    run(go())


def test_follow_ends_when_its_queue_overflows(eng, app, monkeypatch):
    monkeypatch.setattr(feed_module, "QUEUE_MAX", 2)
    law(eng, 1)

    async def go():
        await app.state.feed.step()
        agen = follow(app.state.feed, everything())
        await until_ready(agen)
        law(eng, 3, start=2000.0)
        await app.state.feed.step()
        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()
        assert app.state.feed.subscribers == set()
    run(go())


def test_feed_step_fetches_in_batches(eng, app, monkeypatch):
    real = app.state.feed.fetch
    monkeypatch.setattr(feed_module, "FETCH_ROWS", 2)
    monkeypatch.setattr(app.state.feed, "fetch", lambda after, upto=None: real(after, upto, limit=2))
    law(eng, 5)
    seen = []

    class Sub:
        def offer(self, rows):
            seen.append([t.id for t in rows])

    app.state.feed.subscribers.add(Sub())
    run(app.state.feed.step())
    assert app.state.feed.last_id == 5
    assert seen == [[1, 2], [3, 4], [5]]


def test_feed_run_survives_errors_and_is_cancelled_cleanly(eng, app, monkeypatch):
    monkeypatch.setattr(feed_module, "POLL_S", 0)
    calls = []

    async def flaky(recheck=False):
        calls.append(recheck)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        if len(calls) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(app.state.feed, "step", flaky)
    with pytest.raises(asyncio.CancelledError):
        run(app.state.feed.run())
    assert len(calls) == 3


# ---------------------------------------------------------------- /api/stream (SSE)

def request(app, headers=()):
    return Request({"app": app, "type": "http", "method": "GET", "path": "/api/stream", "query_string": b"",
                    "headers": [(k.lower().encode(), v.encode()) for k, v in headers]})


async def events(resp, n):
    out, it = [], resp.body_iterator
    for _ in range(n):
        out.append(await it.__anext__())
    await it.aclose()
    return out


def test_sse_replays_after_last_event_id(eng, app):
    law(eng, 3)

    async def go():
        await app.state.feed.step()
        resp = await stream(request(app, [("Last-Event-ID", "1")]), everything(), after=None)
        assert resp.media_type == "text/event-stream"
        out = await events(resp, 4)
        assert out[0] == "retry: 3000\n\n"
        assert out[1].startswith("id: 2\nevent: transmission\ndata: {")
        assert json.loads(out[2].split("data: ", 1)[1])["text"] == "law 2"
        assert out[3] == "id: 3\nevent: ready\ndata: {}\n\n"
    run(go())


def test_sse_gap_and_keepalive(eng, app, monkeypatch):
    monkeypatch.setattr(feed_module, "CATCHUP_MAX", 1)
    monkeypatch.setattr(feed_module, "KEEPALIVE_S", 0.01)
    law(eng, 3)

    async def go():
        await app.state.feed.step()
        resp = await stream(request(app), everything(), after=0)
        out = await events(resp, 5)
        assert out[1] == "event: gap\ndata: {}\n\n"
        assert out[2].startswith("id: 3\nevent: transmission")
        assert out[3] == "id: 3\nevent: ready\ndata: {}\n\n"
        assert out[4] == "id: 3\n: keepalive\n\n"
    run(go())


# ---------------------------------------------------------------- /api/ws

@pytest.fixture
def live(eng, app, monkeypatch):
    """start() gives a TestClient with the app's lifespan running (the feed polls every 10 ms). Called
    after a test's first rows are in, so that the feed starts with them, as the API does on startup."""
    monkeypatch.setattr(feed_module, "POLL_S", 0.01)
    with contextlib.ExitStack() as stack:
        yield lambda: stack.enter_context(TestClient(app))


def receive_until(ws, pred, limit=50):
    out = []
    for _ in range(limit):
        m = ws.receive_json()
        out.append(m)
        if pred(m):
            return out
    raise AssertionError(f"not received: {out}")


def test_ws_subscribe_replay_then_live(eng, live):
    law(eng, 2)
    fire(eng)
    with live().websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "subscribe", "id": 1, "after": 0, "category": ["law"]})
        msgs = receive_until(ws, lambda m: m["type"] == "ready")
        assert [(m["type"], m["sub"], m.get("data", {}).get("id")) for m in msgs] == [
            ("transmission", 1, 1), ("transmission", 1, 2), ("ready", 1, None)]
        assert msgs[-1]["last_id"] == 3
        assert msgs[0]["data"]["words"] == [["law", 0.9], ["0", 0.9]]
        fire(eng, start=4000.0)
        law(eng, 1, start=5000.0)
        m = ws.receive_json()
        assert (m["type"], m["sub"], m["data"]["id"], m["data"]["text"]) == ("transmission", 1, 5, "law 0")


def test_ws_resubscribe_replaces_the_subscription(eng, live):
    law(eng, 1)
    fire(eng)
    with live().websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "subscribe", "id": 1, "category": ["fire"]})
        assert ws.receive_json() == {"type": "ready", "sub": 1, "last_id": 2}
        ws.send_json({"type": "subscribe", "id": 2, "category": ["law"], "after": 0})
        msgs = receive_until(ws, lambda m: m["type"] == "ready")
        assert [(m["type"], m["sub"]) for m in msgs] == [("transmission", 2), ("ready", 2)]
        fire(eng, "fire again", start=3000.0)
        law(eng, 1, start=4000.0)
        law(eng, 1, start=5000.0)
        msgs = receive_until(ws, lambda m: m["type"] == "transmission" and m["data"]["id"] == 5)
        assert {(m["sub"], m["data"]["text"]) for m in msgs} == {(2, "law 0")}


def test_ws_bad_messages_get_an_error_and_the_socket_carries_on(eng, live):
    with live().websocket_connect("/api/ws") as ws:
        for bad in ["not json", json.dumps({"type": "unsubscribe"}),
                    json.dumps({"type": "subscribe", "q": "x" * (MAX_Q + 1)}),
                    json.dumps({"type": "subscribe", "category": ["x" * (MAX_NAME + 1)]}),
                    json.dumps({"type": "subscribe", "tgid": list(range(MAX_LIST + 1))}),
                    json.dumps({"type": "subscribe", "tgid": ["abc"]})]:
            ws.send_text(bad)
            m = ws.receive_json()
            assert m["type"] == "error" and "sub" not in m and len(m["detail"]) <= 500
        ws.send_json({"type": "subscribe", "id": 7})
        assert ws.receive_json() == {"type": "ready", "sub": 7, "last_id": 0}


def test_ws_gap(eng, live, monkeypatch):
    monkeypatch.setattr(feed_module, "CATCHUP_MAX", 1)
    law(eng, 3)
    with live().websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "subscribe", "id": 1, "after": 0})
        msgs = receive_until(ws, lambda m: m["type"] == "ready")
        assert [m["type"] for m in msgs] == ["gap", "transmission", "ready"]


def test_ws_foreign_origin_is_refused(eng, live):
    client = live()
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect("/api/ws", headers={"Origin": "http://evil.example"}):
        pass
    assert e.value.code == 1008
    with client.websocket_connect("/api/ws", headers={"Origin": "http://testserver"}) as ws:
        ws.send_json({"type": "subscribe", "id": 1})
        assert ws.receive_json()["type"] == "ready"


def test_ws_follows_a_replaced_database(eng, live, monkeypatch):
    monkeypatch.setattr(feed_module, "RECHECK_S", 0)       # check for ids going back on every poll
    law(eng, 5)
    with live().websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "subscribe", "id": 1})
        assert ws.receive_json() == {"type": "ready", "sub": 1, "last_id": 5}
        with Session(eng) as s, s.begin():
            s.execute(delete(Call).where(Call.id > 2))
            s.execute(text("UPDATE sqlite_sequence SET seq = 2"))
        law(eng, 1, start=9000.0)                  # id 3
        msgs = receive_until(ws, lambda m: m["type"] == "ready")
        assert msgs[0]["type"] == "gap" and msgs[-1]["last_id"] in (2, 3)
        law(eng, 1, start=9500.0)                  # id 4: delivered live
        # (id 3 comes first too if the feed polled between the delete and the insert)
        m = receive_until(ws, lambda m: m["type"] == "transmission" and m["data"]["ts"] == 9500.0)[-1]
        assert (m["sub"], m["data"]["id"]) == (1, 4)
