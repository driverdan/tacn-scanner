"""HTTP API over the scanner's transcript database (scanner_db.py).

Run with uvicorn (the `api` service in compose.yaml does):  uvicorn api:app --host 0.0.0.0 --port 8000
Interactive docs at /docs, the web UI (web/) at /. Reads the database only; the transcriber writes it.

/api/ws (WebSocket, used by the web UI) and /api/stream (Server-Sent Events, for curl and the like)
push new transmissions. One background task (Feed) polls the database for new rows every POLL_S
seconds and hands them to every open feed, each of which filters them itself, so the polling cost
doesn't grow with the number of clients.

Times in responses are ISO 8601 in the server's timezone. `since`/`until` take ISO 8601 (no timezone =
the server's) or Unix seconds.
"""
import asyncio
import contextlib
import datetime as dt
import logging
import os
import time
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session, selectinload

import scanner_db
from scanner_db import Call, Talkgroup, Transmission

MEDIA_DIR = os.path.abspath(os.environ.get("SCANNER_MEDIA_DIR") or os.path.join(scanner_db.DATA_DIR, "media"))
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
MAX_LIMIT = 1000
POLL_S = 1.0          # how often the feed looks for new transmissions
FETCH_ROWS = 500      # rows per feed query (a backfill burst takes several)
KEEPALIVE_S = 15      # a comment line this often keeps proxies from closing an idle stream
QUEUE_MAX = 2000      # per stream; a client that falls this far behind is disconnected, then resumes
CATCHUP_MAX = 5000    # a resuming stream replays at most this many transmission ids, else sends `gap`
RECHECK_S = 60        # how often the feed checks that ids haven't gone backwards (rows deleted, db replaced)
HEALTH_SCAN = 20000   # /api/health looks for the latest transcription among this many newest calls
MAX_Q = 200           # characters of text search
MAX_LIST = 500        # values of one repeatable filter (the UI sends a few dozen talkgroups at most)
MAX_NAME = 128        # characters of one category or agency (Talkgroup's columns are this wide)

log = logging.getLogger("uvicorn.error")
engine = scanner_db.make_engine()


@contextlib.asynccontextmanager
async def lifespan(_app):
    # Before serving: a stream that opened while last_id was still 0 would skip its replay.
    feed.last_id = await asyncio.to_thread(feed.max_id)
    task = asyncio.create_task(feed.run())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    engine.dispose()


app = FastAPI(title="Scanner transcripts", version="1.0", lifespan=lifespan,
              description="Transcribed radio calls from trunk-recorder, by talkgroup, agency and category.")


def db():
    with Session(engine) as s:
        yield s


DB = Annotated[Session, Depends(db)]


def iso(t):
    return None if t is None else dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="milliseconds")


def epoch(d):
    return None if d is None else (d if d.tzinfo else d.astimezone()).timestamp()


# ---------------------------------------------------------------- response models

class TalkgroupOut(BaseModel):
    tgid: int
    name: str
    agency: str | None
    category: str | None


class TransmissionOut(BaseModel):
    id: int
    call_id: int
    index: int
    time: str
    ts: float      # the same time, exact, in Unix seconds (for before_time)
    offset: float  # seconds into the call's audio
    duration: float | None
    tgid: int
    talkgroup: str
    agency: str | None
    category: str | None
    rid: int | None
    freq: int | None
    error_count: int | None
    text: str
    words: list | None = None
    audio_url: str


class CallOut(BaseModel):
    id: int
    time: str
    ts: float      # the same time, exact, in Unix seconds (for before_time)
    stop_time: str | None
    duration: float | None
    tgid: int
    talkgroup: str
    agency: str | None
    category: str | None
    system: str | None
    freq: int | None
    emergency: bool
    text: str
    model: str | None
    device: str | None
    proc_s: float | None
    transcribed_at: str | None
    audio_path: str
    audio_type: str
    json_path: str
    audio_url: str
    transmissions: list[TransmissionOut] | None = None
    meta: dict | None = None


class Page(BaseModel):
    next_offset: int | None  # pass as `offset` for the next page; null on the last one


class TransmissionPage(Page):
    items: list[TransmissionOut]
    last_id: int  # the newest transmission id when the page was read: subscribe to the feed after it


class CallPage(Page):
    items: list[CallOut]


def audio_url(call_id):
    return app.url_path_for("call_audio", call_id=call_id)


def tx_out(t, call_tg, words=False):
    return TransmissionOut(
        id=t.id, call_id=t.call_id, index=t.idx, time=iso(t.start_time), ts=t.start_time, offset=t.offset, duration=t.duration,
        tgid=t.tgid, talkgroup=call_tg.name, agency=call_tg.agency, category=call_tg.category, rid=t.rid,
        freq=t.freq, error_count=t.error_count, text=t.text, words=t.words if words else None,
        audio_url=audio_url(t.call_id))


def call_out(c, transmissions=False, words=False, meta=False):
    tg = c.talkgroup
    return CallOut(
        id=c.id, time=iso(c.start_time), ts=c.start_time, stop_time=iso(c.stop_time), duration=c.duration, tgid=c.tgid,
        talkgroup=tg.name, agency=tg.agency, category=tg.category, system=c.system, freq=c.freq,
        emergency=c.emergency, text=c.text, model=c.model, device=c.device, proc_s=c.proc_s,
        transcribed_at=iso(c.transcribed_at), audio_path=c.audio_path, audio_type=c.audio_type,
        json_path=c.json_path, audio_url=audio_url(c.id),
        transmissions=[tx_out(t, tg, words) for t in c.transmissions] if transmissions else None,
        meta=c.meta if meta else None)


# ---------------------------------------------------------------- filters

def where_talkgroup(stmt, category, agency):
    """`stmt` (which selects from Talkgroup) limited to these categories and agencies, ignoring case."""
    if category:
        stmt = stmt.where(func.lower(Talkgroup.category).in_([c.lower() for c in category]))
    if agency:
        stmt = stmt.where(func.lower(Talkgroup.agency).in_([a.lower() for a in agency]))
    return stmt


class Filters:
    """Query parameters shared by /api/calls and /api/transmissions. Repeat a parameter for OR
    (`?category=law&category=fire`); different parameters combine with AND."""

    def __init__(
        self,
        tgid: Annotated[list[int] | None, Query(max_length=MAX_LIST, description="talkgroup ID (repeatable)")] = None,
        category: Annotated[list[str] | None, Query(
            max_length=MAX_LIST, description="talkgroup category, e.g. law, fire, ems (repeatable)")] = None,
        agency: Annotated[list[str] | None, Query(
            max_length=MAX_LIST, description="agency, as in /api/talkgroups (repeatable)")] = None,
        rid: Annotated[list[int] | None, Query(max_length=MAX_LIST, description="radio ID (repeatable)")] = None,
        q: Annotated[str | None, Query(max_length=MAX_Q, description="text contains (case-insensitive)")] = None,
        since: Annotated[dt.datetime | None, Query(description="at or after (ISO 8601 or Unix seconds)")] = None,
        until: Annotated[dt.datetime | None, Query(description="before (ISO 8601 or Unix seconds)")] = None,
        before_time: Annotated[float | None, Query(description=(
            "with before_id: only items that sort after this one in newest-first order: pass the last "
            "item's `ts` and `id` to get the next page without skipping items with the same time"))] = None,
        before_id: Annotated[int | None, Query()] = None,
        order: Annotated[Literal["asc", "desc"], Query(description="by time")] = "desc",
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        if (before_time is None) != (before_id is None) or (before_time is not None and order != "desc"):
            raise HTTPException(422, "before_time and before_id go together, with order=desc")
        self.tgid, self.category, self.agency, self.rid, self.q = tgid, category, agency, rid, q
        self.since, self.until, self.order, self.limit, self.offset = epoch(since), epoch(until), order, limit, offset
        self.before = (before_time, before_id) if before_time is not None else None

    def apply(self, stmt, model):
        """Add the filters to `stmt`, which selects from `model` (Call or Transmission)."""
        if self.tgid:
            stmt = stmt.where(model.tgid.in_(self.tgid))
        if self.category or self.agency:
            stmt = stmt.where(model.tgid.in_(where_talkgroup(select(Talkgroup.tgid), self.category, self.agency)))
        if self.rid:
            rids = self.rid
            stmt = stmt.where(model.rid.in_(rids) if model is Transmission else
                              model.id.in_(select(Transmission.call_id).where(Transmission.rid.in_(rids))))
        if self.q:
            esc = self.q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            stmt = stmt.where(model.text.ilike(f"%{esc}%", escape="\\"))
        if self.since is not None:
            stmt = stmt.where(model.start_time >= self.since)
        if self.until is not None:
            stmt = stmt.where(model.start_time < self.until)
        if self.before:
            bt, bid = self.before
            stmt = stmt.where(or_(model.start_time < bt, and_(model.start_time == bt, model.id < bid)))
        key = (model.start_time, model.id)
        stmt = stmt.order_by(*(k.desc() for k in key) if self.order == "desc" else key)
        return stmt.limit(self.limit + 1).offset(self.offset)

    def page(self, rows):
        more = len(rows) > self.limit
        return rows[:self.limit], (self.offset + self.limit if more else None)


# ---------------------------------------------------------------- endpoints

@app.get("/api/health")
def health(s: DB):
    """`latest_transcription`: when the transcriber last stored a call (null if not among the newest
    HEALTH_SCAN, e.g. right after importing transcripts.jsonl, whose calls have no transcribed_at)."""
    s.execute(text("SELECT 1"))
    # transcribed_at has no index, and max() over it reads the whole table. Ids follow insertion, so
    # walk back from the newest id instead, over a bounded range: imported calls have it NULL.
    top = select(func.max(Call.id)).scalar_subquery()
    latest = s.scalar(select(Call.transcribed_at).where(Call.id > top - HEALTH_SCAN, Call.transcribed_at.is_not(None))
                      .order_by(Call.id.desc()).limit(1))
    return {"status": "ok", "latest_transcription": iso(latest)}


@app.get("/api/talkgroups", response_model=list[TalkgroupOut])
def talkgroups(
    s: DB,
    category: Annotated[list[str] | None, Query(max_length=MAX_LIST)] = None,
    agency: Annotated[list[str] | None, Query(max_length=MAX_LIST)] = None,
):
    """Talkgroups, with their agency and category (from config/talkgroups.tsv)."""
    stmt = where_talkgroup(select(Talkgroup).order_by(Talkgroup.tgid), category, agency)
    return [TalkgroupOut(tgid=t.tgid, name=t.name, agency=t.agency, category=t.category) for t in s.scalars(stmt)]


@app.get("/api/transmissions", response_model=TransmissionPage)
def list_transmissions(
    s: DB, f: Annotated[Filters, Depends()],
    empty: Annotated[bool, Query(description="include transmissions with no text")] = False,
    words: Annotated[bool, Query(description="include per-word probabilities")] = False,
):
    """Transcribed transmissions (one radio keying up), newest first by default."""
    last_id = s.scalar(select(func.max(Transmission.id))) or 0  # before the page: the feed replays what follows
    stmt = select(Transmission, Talkgroup).join(Talkgroup, Talkgroup.tgid == Transmission.tgid)
    if not empty:
        stmt = stmt.where(Transmission.text != "")
    rows, nxt = f.page(s.execute(f.apply(stmt, Transmission)).all())
    return TransmissionPage(items=[tx_out(t, tg, words) for t, tg in rows], next_offset=nxt, last_id=last_id)


@app.get("/api/calls", response_model=CallPage)
def list_calls(
    s: DB, f: Annotated[Filters, Depends()],
    transmissions: Annotated[bool, Query(description="include each call's transmissions")] = False,
    words: Annotated[bool, Query(description="include per-word probabilities (with transmissions)")] = False,
    emergency: Annotated[bool | None, Query()] = None,
):
    """Transcribed calls, newest first by default."""
    stmt = select(Call)
    if transmissions:
        stmt = stmt.options(selectinload(Call.transmissions))
    if emergency is not None:
        stmt = stmt.where(Call.emergency == emergency)
    rows, nxt = f.page(s.scalars(f.apply(stmt, Call)).unique().all())
    return CallPage(items=[call_out(c, transmissions, words) for c in rows], next_offset=nxt)


def get_call(s, call_id):
    c = s.get(Call, call_id)
    if c is None:
        raise HTTPException(404, "no such call")
    return c


@app.get("/api/calls/{call_id}", response_model=CallOut)
def call_detail(s: DB, call_id: int,
                meta: Annotated[bool, Query(description="include trunk-recorder's call JSON")] = False):
    """One call with its transmissions and word probabilities."""
    return call_out(get_call(s, call_id), transmissions=True, words=True, meta=meta)


@app.get("/api/calls/{call_id}/audio", name="call_audio")
def call_audio(s: DB, call_id: int):
    """The call's recording. Supports Range requests, so players can seek to a transmission's offset."""
    c = get_call(s, call_id)
    path = os.path.normpath(os.path.join(MEDIA_DIR, c.audio_path))  # not realpath: media/ may hold symlinks
    if os.path.commonpath([path, MEDIA_DIR]) != MEDIA_DIR or not os.path.isfile(path):
        raise HTTPException(404, "recording not available")
    return FileResponse(path, media_type="audio/wav" if c.audio_type == "wav" else None,
                        filename=os.path.basename(path), content_disposition_type="inline")


# ---------------------------------------------------------------- live stream

class StreamFilters:
    """The filters of /api/stream, applied in Python to each new transmission."""

    def __init__(
        self,
        tgid: Annotated[list[int] | None, Query(max_length=MAX_LIST, description="talkgroup ID (repeatable)")] = None,
        category: Annotated[list[str] | None, Query(max_length=MAX_LIST, description="talkgroup category (repeatable)")] = None,
        agency: Annotated[list[str] | None, Query(max_length=MAX_LIST, description="agency (repeatable)")] = None,
        rid: Annotated[list[int] | None, Query(max_length=MAX_LIST, description="radio ID (repeatable)")] = None,
        q: Annotated[str | None, Query(max_length=MAX_Q, description="text contains (case-insensitive)")] = None,
    ):
        self.tgid = set(tgid or ())
        self.category = {c.lower() for c in category or ()}
        self.agency = {a.lower() for a in agency or ()}
        self.rid = set(rid or ())
        self.q = (q or "").lower()

    def match(self, t):
        return bool(t.text) and (
            (not self.tgid or t.tgid in self.tgid)
            and (not self.category or (t.category or "").lower() in self.category)
            and (not self.agency or (t.agency or "").lower() in self.agency)
            and (not self.rid or t.rid in self.rid)
            and (not self.q or self.q in t.text.lower()))


class Subscriber:
    def __init__(self, filters):
        self.filters = filters
        self.queue = asyncio.Queue(QUEUE_MAX)
        self.seen = 0          # the highest transmission id handed to this stream, matching or not
        self.ended = False     # overflowed, or the feed restarted: follow() returns

    def offer(self, rows):
        if self.ended:
            return
        for t in rows:
            if self.filters.match(t):
                try:
                    self.queue.put_nowait(t)
                except asyncio.QueueFull:
                    self.ended = True
                    return
            self.seen = max(self.seen, t.id)

    def end(self):
        self.ended = True
        with contextlib.suppress(asyncio.QueueFull):  # wakes follow(); a full queue returns at once anyway
            self.queue.put_nowait(None)


class Feed:
    """Polls for transmissions with ids above the last one seen and hands them to every subscriber.
    Ids grow with insertion, so a backfilled old call shows up here too (with its old time)."""

    def __init__(self):
        self.last_id = 0
        self.subscribers = set()

    @staticmethod
    def fetch(after, upto=None, limit=FETCH_ROWS):
        """TransmissionOut for ids in (after, upto], oldest first, empty ones included."""
        with Session(engine) as s:
            stmt = (select(Transmission, Talkgroup).join(Talkgroup, Talkgroup.tgid == Transmission.tgid)
                    .where(Transmission.id > after).order_by(Transmission.id).limit(limit))
            if upto is not None:
                stmt = stmt.where(Transmission.id <= upto)
            return [tx_out(t, tg, words=True) for t, tg in s.execute(stmt)]

    @staticmethod
    def max_id():
        with Session(engine) as s:
            return s.scalar(select(func.max(Transmission.id))) or 0

    async def step(self, recheck=False):
        """One poll: hand every new transmission to the subscribers. With `recheck`, first check that the
        ids haven't gone back."""
        if recheck:
            # Ids only grow (the tables use AUTOINCREMENT), unless the database was replaced or
            # restored from a backup: then carry on from the new top instead of waiting for it, and
            # end every open stream, which only passes ids above where it started (see follow()).
            top = await asyncio.to_thread(self.max_id)
            if top < self.last_id:
                log.warning("feed: transmission ids went back from %d to %d; following from there",
                            self.last_id, top)
                self.last_id = top
                for sub in list(self.subscribers):
                    sub.end()
        while True:
            rows = await asyncio.to_thread(self.fetch, self.last_id)
            if not rows:
                break
            self.last_id = rows[-1].id
            for sub in list(self.subscribers):
                sub.offer(rows)
            if len(rows) < FETCH_ROWS:
                break

    async def run(self):
        checked = time.monotonic()
        while True:
            try:
                recheck = time.monotonic() - checked > RECHECK_S
                if recheck:
                    checked = time.monotonic()
                await self.step(recheck)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # e.g. the database locked for longer than busy_timeout: try again
                log.warning("feed: %r", e)
            await asyncio.sleep(POLL_S)


feed = Feed()


async def follow(f, after=None):
    """The live feed for one client: ("transmission", TransmissionOut) for each new matching transmission,
    after replaying those with ids above `after` (if given). Also yields ("ready", last id) once the
    replay is done, ("gap", None) if `after` is too far back to replay all of it, and every KEEPALIVE_S
    without traffic ("position", highest id looked at), so a client resuming from there skips what
    didn't match. Ends if the client falls QUEUE_MAX behind, or when the feed finds that the ids went back
    (database replaced): resume from the last id received either way. Ids only go up within one follow(),
    but when `after` is above every id in the database, it yields "gap" and a "ready" below `after`, which
    the client must take as its new resume point as is, not with max()."""
    sub = Subscriber(f)
    feed.subscribers.add(sub)  # before reading last_id, with no await between: nothing falls in the gap
    hi = feed.last_id
    sub.seen = hi
    try:
        if after is not None and after > hi:
            # Either the client read a newer id from /api/transmissions than the feed has polled yet (then it
            # has those rows: pass only what follows), or its id is from a database since replaced (then
            # what it holds is stale, and the new rows have lower ids: start from the new top).
            if after <= await asyncio.to_thread(feed.max_id):
                hi = after
                sub.seen = max(sub.seen, hi)
            else:
                yield "gap", None
        elif after is not None and after < hi:
            start = after
            if hi - after > CATCHUP_MAX:
                start = hi - CATCHUP_MAX
                yield "gap", None
            while start < hi:
                rows = await asyncio.to_thread(feed.fetch, start, hi)
                if not rows:
                    break
                start = rows[-1].id
                for t in rows:
                    if f.match(t):
                        yield "transmission", t
        yield "ready", hi
        while not sub.ended:
            try:
                t = await asyncio.wait_for(sub.queue.get(), KEEPALIVE_S)
            except TimeoutError:
                yield "position", sub.seen
                continue
            if t is None:
                break
            if t.id > hi:
                yield "transmission", t
    finally:
        feed.subscribers.discard(sub)


def sse(event, data, event_id=None):
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {data}\n\n"


@app.get("/api/stream", response_class=StreamingResponse,
         responses={200: {"content": {"text/event-stream": {}}}})
async def stream(
    request: Request, f: Annotated[StreamFilters, Depends()],
    after: Annotated[int | None, Query(description="also send matching transmissions with ids above this")] = None,
):
    """New transcribed transmissions as Server-Sent Events, for clients like `curl -N` (the web UI uses
    /api/ws): `event: transmission`, `data:` one /api/transmissions item (with words), `id:` its id.
    A reconnecting EventSource sends Last-Event-ID and gets what it missed. `event: gap` means more was
    missed than can be replayed, or the database was replaced: reload the list."""
    last = request.headers.get("last-event-id", "")
    if last.isdigit():
        after = int(last)

    async def events():
        yield "retry: 3000\n\n"
        async for kind, x in follow(f, after):
            if kind == "transmission":
                yield sse("transmission", x.model_dump_json(), x.id)
            elif kind == "position":
                yield f"id: {x}\n: keepalive\n\n"
            else:
                yield sse(kind, "{}", x)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


Name = Annotated[str, Field(max_length=MAX_NAME)]


class Subscribe(BaseModel):
    """A WebSocket client's message: (re)subscribe with these filters, replaying ids above `after`."""
    type: Literal["subscribe"]
    id: int = 0  # echoed as `sub` in every message for this subscription
    tgid: list[int] = Field([], max_length=MAX_LIST)
    category: list[Name] = Field([], max_length=MAX_LIST)
    agency: list[Name] = Field([], max_length=MAX_LIST)
    rid: list[int] = Field([], max_length=MAX_LIST)
    q: str | None = Field(None, max_length=MAX_Q)
    after: int | None = None


@app.websocket("/api/ws")
async def ws_feed(ws: WebSocket):
    """The live feed over a WebSocket (the web UI's). The client sends
    `{"type": "subscribe", "id": N, "tgid": [...], "category": [...], "agency": [...], "rid": [...],
    "q": "...", "after": ID}`, and again whenever its filters change, which replaces the subscription.
    The server sends, each with `"sub": N`: `{"type": "transmission", "data": {...}}` (an
    /api/transmissions item with words), `{"type": "ready", "last_id": ID}` once the replay is done (resume
    from there, even when it is lower: the database was replaced), `{"type": "position", "last_id": ID}`
    when idle (resume from there), and `{"type": "gap"}` if `after` is too far back to replay, or from a
    replaced database (reload the list). Bad messages get `{"type": "error"}`."""
    # Browsers let any page open a WebSocket to any host, so refuse pages from other sites. Clients
    # that aren't browsers send no Origin.
    origin = ws.headers.get("origin")
    if origin and origin.split("://", 1)[-1] != ws.headers.get("host"):
        await ws.close(code=1008)
        return
    await ws.accept()
    pump = None

    async def run(msg):
        f = StreamFilters(tgid=msg.tgid, category=msg.category, agency=msg.agency, rid=msg.rid, q=msg.q)
        after = msg.after
        try:
            # follow() ends when this client falls too far behind, or the database was replaced: carry on
            # where it was. Its ids only go up within one follow(), but "ready" may come down from `after`
            # after a replacement, and then the resume point has to come down with it, hence no max().
            while True:
                async for kind, x in follow(f, after):
                    if kind == "transmission":
                        after = x.id
                        await ws.send_text(f'{{"type":"transmission","sub":{msg.id},"data":{x.model_dump_json()}}}')
                    elif kind == "gap":
                        await ws.send_json({"type": "gap", "sub": msg.id})
                    else:
                        after = x
                        await ws.send_json({"type": kind, "sub": msg.id, "last_id": x})
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass  # the client went away mid-send; the receive loop sees the disconnect too
        except asyncio.CancelledError:
            raise  # replaced by a new subscription, or the socket closed
        except Exception as e:  # e.g. the database failed during a replay: let the client reconnect
            log.warning("ws feed: %r", e)
            try:
                await ws.close(code=1011)
            except Exception:
                pass

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = Subscribe.model_validate_json(raw)
            except ValueError as e:
                await ws.send_json({"type": "error", "detail": str(e)[:500]})
                continue
            if pump:
                pump.cancel()
            pump = asyncio.create_task(run(msg))
    except WebSocketDisconnect:
        pass
    finally:
        if pump:
            pump.cancel()


# The web UI. Mounted last, so the /api routes above take precedence.
if os.path.isdir(WEB_DIR):
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
