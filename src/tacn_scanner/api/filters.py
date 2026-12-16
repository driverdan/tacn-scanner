"""The query filters: `Filters` as SQL, for the lists, and `StreamFilters` in Python, for the live feed.
The two must agree on what matches."""
import datetime as dt
from typing import Annotated, Literal

from fastapi import HTTPException, Query
from sqlalchemy import and_, func, or_, select

from tacn_scanner.db.models import Talkgroup, Transmission

MAX_LIMIT = 1000
MAX_Q = 200           # characters of text search
MAX_LIST = 500        # values of one repeatable filter (the UI sends a few dozen talkgroups at most)
MAX_NAME = 128        # characters of one category or agency (Talkgroup's columns are this wide)


def epoch(d):
    return None if d is None else (d if d.tzinfo else d.astimezone()).timestamp()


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
        after_time: Annotated[float | None, Query(description=(
            "with after_id and order=asc: only items that sort after this one in oldest-first order: "
            "before_time's counterpart, for paging towards the present"))] = None,
        after_id: Annotated[int | None, Query()] = None,
        order: Annotated[Literal["asc", "desc"], Query(description="by time")] = "desc",
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        if (before_time is None) != (before_id is None) or (before_time is not None and order != "desc"):
            raise HTTPException(422, "before_time and before_id go together, with order=desc")
        if (after_time is None) != (after_id is None) or (after_time is not None and order != "asc"):
            raise HTTPException(422, "after_time and after_id go together, with order=asc")
        self.tgid, self.category, self.agency, self.rid, self.q = tgid, category, agency, rid, q
        self.since, self.until, self.order, self.limit, self.offset = epoch(since), epoch(until), order, limit, offset
        self.before = (before_time, before_id) if before_time is not None else None
        self.after = (after_time, after_id) if after_time is not None else None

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
        if self.after:
            at, aid = self.after  # the >= lets SQLite search the start_time index: the or_ alone makes it scan
            stmt = stmt.where(model.start_time >= at, or_(model.start_time > at, model.id > aid))
        key = (model.start_time, model.id)
        stmt = stmt.order_by(*(k.desc() for k in key) if self.order == "desc" else key)
        return stmt.limit(self.limit + 1).offset(self.offset)

    def page(self, rows):
        more = len(rows) > self.limit
        return rows[:self.limit], (self.offset + self.limit if more else None)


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
