"""db/store.py: storing calls, and reading them back."""
import pytest
from conftest import add_call, count
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tacn_scanner.db.models import Call, Talkgroup, Transmission
from tacn_scanner.db.store import (
    add_pending,
    count_pending,
    done_calls,
    mark_all_old,
    mark_ready,
    next_pending,
    pending_state,
    remove_pending,
    save_call,
    set_aside,
    transcript_records,
)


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


def test_pending_calls_add_ready_take_and_remove(engine):
    assert add_pending(engine, "tacn/b.json", 2.0) is True
    assert add_pending(engine, "tacn/b.json", 2.0) is False          # a duplicate changes nothing
    assert pending_state(engine, "tacn/b.json") is False
    assert next_pending(engine, old=False) is None                    # not ready: not taken
    add_pending(engine, "tacn/a.json", 1.0)
    add_pending(engine, "tacn/c.json", 3.0, old=True)
    for p in ("tacn/a.json", "tacn/b.json", "tacn/c.json"):
        mark_ready(engine, p)
    assert next_pending(engine, old=False) == "tacn/a.json"           # oldest first
    set_aside(engine, "tacn/a.json", 7.0)
    assert next_pending(engine, old=False, run=7.0) == "tacn/b.json"
    assert next_pending(engine, old=False, run=8.0) == "tacn/a.json"   # set aside by another run only
    set_aside(engine, "tacn/b.json", 7.0)
    assert next_pending(engine, old=False, run=7.0) is None
    assert next_pending(engine, old=True) == "tacn/c.json"
    assert (count_pending(engine), count_pending(engine, old=False)) == (3, 2)
    mark_all_old(engine)
    assert next_pending(engine, old=False) is None and count_pending(engine, old=True) == 3
    remove_pending(engine, "tacn/a.json")
    assert pending_state(engine, "tacn/a.json") is None


def test_next_pending_skips_many_rows_set_aside(engine):
    for i in range(3000):
        add_pending(engine, f"tacn/{i:04}.json", float(i))
        mark_ready(engine, f"tacn/{i:04}.json")
        if i < 2999:
            set_aside(engine, f"tacn/{i:04}.json", 1.0)
    assert next_pending(engine, old=False, run=1.0) == "tacn/2999.json"


def test_no_pending_row_for_a_stored_call(engine):
    add_call(engine, 1027, 1000.0, [(0.0, 101, "one")], json_path="tacn/a.json")
    assert add_pending(engine, "tacn/a.json", 1000.0) is False


def test_save_call_removes_the_pending_row(engine):
    add_pending(engine, "tacn/x-call_1.json", 1.0)
    add_call(engine, 1027, 1000.0, [(0.0, 101, "one")], json_path="tacn/x-call_1.json")
    assert pending_state(engine, "tacn/x-call_1.json") is None
    add_pending(engine, "tacn/y.json", 1.0)                           # stored meanwhile by someone else
    with Session(engine) as s, s.begin():
        s.add(Call(json_path="tacn/y.json", audio_path="y.wav", tgid=1027, start_time=1.0))
    dup = Call(json_path="tacn/y.json", audio_path="y.wav", tgid=1027, start_time=1.0)
    assert save_call(engine, dup, []) is False
    assert pending_state(engine, "tacn/y.json") is None


def test_a_rolled_back_save_keeps_the_pending_row(engine):
    add_pending(engine, "tacn/bad.json", 1.0)
    bad = Transmission(idx=None, tgid=1027, start_time=1.0, offset=0.0)
    with pytest.raises(IntegrityError):
        save_call(engine, Call(json_path="tacn/bad.json", audio_path="bad.wav", tgid=1027, start_time=1.0), [bad])
    assert pending_state(engine, "tacn/bad.json") is False
