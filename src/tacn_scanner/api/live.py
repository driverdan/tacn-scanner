"""The live feed's two endpoints: /api/ws (WebSocket, used by the web UI) and /api/stream (Server-Sent
Events, for curl and the like)."""
import asyncio
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from tacn_scanner.api.feed import follow
from tacn_scanner.api.filters import MAX_LIST, MAX_NAME, MAX_Q, StreamFilters

log = logging.getLogger("uvicorn.error")
router = APIRouter()


def sse(event, data, event_id=None):
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {data}\n\n"


@router.get("/api/stream", response_class=StreamingResponse,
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
        async for kind, x in follow(request.app.state.feed, f, after):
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


@router.websocket("/api/ws")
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
                async for kind, x in follow(ws.app.state.feed, f, after):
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
