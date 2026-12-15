"""Storing calls, and reading back what has been stored."""
import datetime as dt

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tacn_scanner.db.models import Call, Transmission
from tacn_scanner.db.talkgroups import ensure_talkgroup


def done_calls(engine):
    """The json_path of every call in the database."""
    with Session(engine) as s:
        return set(s.scalars(select(Call.json_path)))


def save_call(engine, call, txs):
    """Store a Call and its Transmissions in one transaction. False if the call was already there."""
    with Session(engine) as s:
        try:
            with s.begin():
                ensure_talkgroup(s, call.tgid, call.talkgroup_tag)
                call.transmissions = txs
                s.add(call)
        except IntegrityError:  # s.begin() has rolled back already
            if s.scalar(select(Call.id).where(Call.json_path == call.json_path)) is not None:
                return False
            raise
    return True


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
