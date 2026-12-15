"""HTTP API over the scanner's transcript database (db/).

Run with uvicorn (the `api` service in compose.yaml does):
  uvicorn --factory tacn_scanner.api.app:create_app --host 0.0.0.0 --port 8000
Interactive docs at /docs, the web UI (static/) at /. Reads the database only; the transcriber writes it.

/api/ws (WebSocket, used by the web UI) and /api/stream (Server-Sent Events, for curl and the like)
push new transmissions: see feed.py.

Times in responses are ISO 8601 in the server's timezone. `since`/`until` take ISO 8601 (no timezone =
the server's) or Unix seconds.
"""
import asyncio
import contextlib
import os

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from tacn_scanner.api import live, routes
from tacn_scanner.api.feed import Feed
from tacn_scanner.db.engine import make_engine
from tacn_scanner.settings import DATA_DIR

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


@contextlib.asynccontextmanager
async def lifespan(app):
    feed = app.state.feed
    # Before serving: a stream that opened while last_id was still 0 would skip its replay.
    feed.last_id = await asyncio.to_thread(feed.max_id)
    task = asyncio.create_task(feed.run())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    app.state.engine.dispose()


def create_app(engine=None, media_dir=None):
    """The API on `engine` (make_engine()'s default database) and the recordings in `media_dir`
    ($SCANNER_MEDIA_DIR, else the data directory's media/)."""
    app = FastAPI(title="Scanner transcripts", version="1.0", lifespan=lifespan,
                  description="Transcribed radio calls from trunk-recorder, by talkgroup, agency and category.")
    app.state.engine = engine if engine is not None else make_engine()
    app.state.media_dir = os.path.abspath(
        media_dir or os.environ.get("SCANNER_MEDIA_DIR") or os.path.join(DATA_DIR, "media"))
    app.state.feed = Feed(app.state.engine)
    app.include_router(routes.router)
    app.include_router(live.router)
    # The web UI. Mounted last, so the /api routes above take precedence.
    if os.path.isdir(STATIC_DIR):
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="web")
    return app
