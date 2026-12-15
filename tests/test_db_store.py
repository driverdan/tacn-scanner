"""db/store.py: storing calls, and reading them back."""
import pytest
from conftest import add_call, count
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tacn_scanner.db.models import Call, Talkgroup, Transmission
from tacn_scanner.db.store import done_calls, save_call, transcript_records


def test_save_call_stores_the_call_with_its_transmissions_once(engine):
    cid = add_call(engine, 1027, 1000.0, [(0.0, 101, "one"), (1.5, 202, "two")], tag="CPD A",
                   json_path="tacn/x-call_1.json")
    with Session(engine) as s:
        c = s.get(Call, cid)
        assert [(t.idx, t.rid, t.text) for t in c.transmissions] == [(0, 101, "one"), (1, 202, "two")]
        assert c.talkgroup.name == "CPD A"         # a talkgroup heard first gets a row named by its tag
    dup = Call(json_path="tacn/x-call_1.json", audio_path="x.wav", tgid=1027, start_time=1.0)
    assert save_call(engine, dup, [Transmission(idx=0, tgid=1027, start_time=1.0, offset=0.0)]) is False
    assert (count(engine, Call), count(engine, Transmission)) == (1, 2)
    assert done_calls(engine) == {"tacn/x-call_1.json"}


def test_save_call_is_one_transaction(engine):
    bad = Transmission(idx=None, tgid=1027, start_time=1.0, offset=0.0)  # idx can't be NULL
    call = Call(json_path="tacn/bad.json", audio_path="bad.wav", tgid=1027, start_time=1.0)
    with pytest.raises(IntegrityError):
        save_call(engine, call, [Transmission(idx=0, tgid=1027, start_time=1.0, offset=0.0), bad])
    assert (count(engine, Call), count(engine, Transmission), count(engine, Talkgroup)) == (0, 0, 0)


def test_transcript_records(engine):
    add_call(engine, 1027, 1000.0, [(0.0, 101, "one"), (1.0, None, "")], json_path="tacn/a.json", tag="CPD")
    recs = list(transcript_records(engine))
    assert [(r["call"], r["text"], r["rid"], r["tag"], r["wav"]) for r in recs] == [
        ("tacn/a.json", "one", 101, "CPD", "tacn/a.wav"), ("tacn/a.json", "", None, "CPD", "tacn/a.wav")]
    assert recs[1]["words"] == []
