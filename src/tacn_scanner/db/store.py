"""Storing calls, and reading back what has been stored."""
import datetime as dt

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tacn_scanner.db.models import Call, PendingCall, Transmission
from tacn_scanner.db.talkgroups import ensure_talkgroup


def done_calls(engine):
    """The json_path of every call in the database."""
    with Session(engine) as s:
        return set(s.scalars(select(Call.json_path)))


def save_call(engine, call, txs):
    """Store a Call and its Transmissions in one transaction, and remove the call's pending_calls row in
    the same one. False if the call was already there (its row is then removed on its own)."""
    with Session(engine) as s:
        try:
            with s.begin():
                ensure_talkgroup(s, call.tgid, call.talkgroup_tag)
                call.transmissions = txs
                s.add(call)
                s.execute(delete(PendingCall).where(PendingCall.json_path == call.json_path))
        except IntegrityError:  # s.begin() has rolled back already
            if s.scalar(select(Call.id).where(Call.json_path == call.json_path)) is not None:
                remove_pending(engine, call.json_path)
                return False
            raise
    return True


def add_pending(engine, json_path, start_time, old=False):
    """Queue an archived call (not ready yet). False, and nothing changes, if it is already stored or queued."""
    with Session(engine) as s, s.begin():
        if s.get(PendingCall, json_path) is not None or s.scalar(
                select(Call.id).where(Call.json_path == json_path)) is not None:
            return False
        s.add(PendingCall(json_path=json_path, start_time=start_time, old=old, ready=False))
    return True


def pending_state(engine, json_path):
    """None if the call has no row, else whether the row is ready."""
    with Session(engine) as s:
        row = s.get(PendingCall, json_path)
        return None if row is None else row.ready


def mark_ready(engine, json_path):
    with Session(engine) as s, s.begin():
        s.execute(update(PendingCall).where(PendingCall.json_path == json_path).values(ready=True))


def mark_all_old(engine):
    """At startup: every row from before is old, so it waits behind new calls (and for --backfill)."""
    with Session(engine) as s, s.begin():
        s.execute(update(PendingCall).where(PendingCall.old.is_(False)).values(old=True))


def remove_pending(engine, json_path):
    with Session(engine) as s, s.begin():
        s.execute(delete(PendingCall).where(PendingCall.json_path == json_path))


def unready_pending(engine):
    """The json_paths of rows not marked ready (left by a kill while their call was being archived)."""
    with Session(engine) as s:
        return list(s.scalars(select(PendingCall.json_path).where(PendingCall.ready.is_(False))))


def next_pending(engine, old, run=None):
    """The json_path of the oldest ready row that is `old` (or not) and not set aside by transcriber run
    `run`; None if there is none."""
    q = (select(PendingCall.json_path).where(PendingCall.ready.is_(True), PendingCall.old.is_(bool(old)))
         .order_by(PendingCall.start_time, PendingCall.json_path).limit(1))
    if run is not None:
        q = q.where((PendingCall.aside_run.is_(None)) | (PendingCall.aside_run != run))
    with Session(engine) as s:
        return s.scalars(q).first()


def set_aside(engine, json_path, run):
    """Leave a row for the next transcriber run: next_pending(run=run) skips it. The row itself stays."""
    with Session(engine) as s, s.begin():
        s.execute(update(PendingCall).where(PendingCall.json_path == json_path).values(aside_run=run))


def count_pending(engine, old=None, ready=True, run=None):
    """How many rows are queued (ready ones by default), optionally only old or only new ones, and without
    those set aside by transcriber run `run`."""
    q = select(func.count()).select_from(PendingCall).where(PendingCall.ready.is_(bool(ready)))
    if old is not None:
        q = q.where(PendingCall.old.is_(bool(old)))
    if run is not None:
        q = q.where((PendingCall.aside_run.is_(None)) | (PendingCall.aside_run != run))
    with Session(engine) as s:
        return s.scalar(q)


def transcript_records(engine):
    """Every transmission as the dict transcripts.jsonl used to hold (call, time, tgid, tag, rid, text,
    duration, model, ...), in call order. For evaluation/."""
    with Session(engine) as s:
        rows = s.execute(select(Transmission, Call).join(Call).order_by(Call.start_time, Call.id, Transmission.idx))
        for t, c in rows:
            yield {
                "time": dt.datetime.fromtimestamp(t.start_time).isoformat(timespec="seconds"),
                "duration": t.duration, "tgid": c.tgid, "tag": c.talkgroup_tag, "rid": t.rid, "freq": t.freq,
                "text": t.text, "words": t.words or [], "model": c.model, "proc_s": c.proc_s,
                "error_count": t.error_count, "call": c.json_path, "wav": c.audio_path,
            }
