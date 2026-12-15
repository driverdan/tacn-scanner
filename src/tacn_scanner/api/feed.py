"""The live feed behind /api/ws and /api/stream.

One background task (Feed) polls the database for new rows every POLL_S seconds and hands them to every
open feed, each of which filters them itself, so the polling cost doesn't grow with the number of clients."""
import asyncio
import contextlib
import logging
import time

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tacn_scanner.api.schemas import tx_out
from tacn_scanner.db.models import Talkgroup, Transmission

POLL_S = 1.0          # how often the feed looks for new transmissions
FETCH_ROWS = 500      # rows per feed query (a backfill burst takes several)
KEEPALIVE_S = 15      # a comment line this often keeps proxies from closing an idle stream
QUEUE_MAX = 2000      # per stream; a client that falls this far behind is disconnected, then resumes
CATCHUP_MAX = 5000    # a resuming stream replays at most this many transmission ids, else sends `gap`
RECHECK_S = 60        # how often the feed checks that ids haven't gone backwards (rows deleted, db replaced)
log = logging.getLogger("uvicorn.error")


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

    def __init__(self, engine):
        self.engine = engine
        self.last_id = 0
        self.subscribers = set()

    def fetch(self, after, upto=None, limit=FETCH_ROWS):
        """TransmissionOut for ids in (after, upto], oldest first, empty ones included."""
        with Session(self.engine) as s:
            stmt = (select(Transmission, Talkgroup).join(Talkgroup, Talkgroup.tgid == Transmission.tgid)
                    .where(Transmission.id > after).order_by(Transmission.id).limit(limit))
            if upto is not None:
                stmt = stmt.where(Transmission.id <= upto)
            return [tx_out(t, tg, words=True) for t, tg in s.execute(stmt)]

    def max_id(self):
        with Session(self.engine) as s:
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


async def follow(feed, f, after=None):
    """The live feed for one client, filtered by `f` (a StreamFilters): ("transmission", TransmissionOut) for
    each new matching transmission, after replaying those with ids above `after` (if given). Also yields
    ("ready", last id) once the replay is done, ("gap", None) if `after` is too far back to replay all of it,
    and every KEEPALIVE_S without traffic ("position", highest id looked at), so a client resuming from there
    skips what didn't match. Ends if the client falls QUEUE_MAX behind, or when the feed finds that the ids
    went back (database replaced): resume from the last id received either way. Ids only go up within one
    follow(), but when `after` is above every id in the database, it yields "gap" and a "ready" below `after`,
    which the client must take as its new resume point as is, not with max()."""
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
