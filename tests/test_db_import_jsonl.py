"""db/import_jsonl.py: the import of the old transcripts.jsonl."""
import datetime as dt
import json
import os
import shutil

import pytest
from conftest import CALL_45, TESTSET_CALLS, count
from sqlalchemy import select
from sqlalchemy.orm import Session

from tacn_scanner.db.import_jsonl import _jsonl_calls, import_jsonl
from tacn_scanner.db.models import Call


def rec(call, text, time_, rid=None, **kw):
    return json.dumps({"call": call, "text": text, "time": time_, "rid": rid, "tgid": 1027, "tag": "CPD A",
                       "duration": 1.0, "model": "large-v3", "words": [[text, 0.5]], **kw})


def test_jsonl_calls_groups_runs_and_the_last_run_wins(tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text("\n".join([
        rec("a.json", "a1", "2026-01-01T00:00:00"), rec("a.json", "a2", "2026-01-01T00:00:01"),
        "not json", "[1, 2]", json.dumps({"text": "no call"}),
        rec("b.json", "b1", "2026-01-01T00:01:00"),
        rec("a.json", "a-again", "2026-01-01T00:00:00"),
        '{"call": "c.json", "te',                  # cut short by a crash
    ]) + "\n")
    calls = _jsonl_calls(str(f))
    assert [(k, [r["text"] for r in recs]) for k, recs in calls] == [("b.json", ["b1"]), ("a.json", ["a-again"])]


def test_import_jsonl_with_and_without_the_call_json(engine, tmp_path):
    media = tmp_path / "media"
    key_json = f"tacn/2026/11/8/{CALL_45}.json"
    (media / "tacn/2026/11/8").mkdir(parents=True)
    shutil.copy(os.path.join(TESTSET_CALLS, CALL_45 + ".json"), media / key_json)
    key_old = "tacn/2026/1/1/1061-1767225600.5_851000000.0-call_7.json"  # its JSON is gone
    f = tmp_path / "t.jsonl"
    f.write_text("\n".join([
        rec(key_json, "Adam", "2026-11-08T00:00:00", 2010012, proc_s=3.5),
        rec(key_json, "copy", "2026-11-08T00:00:02", 2020790),
        rec(key_json, "", "2026-11-08T00:00:03", 2010012),
        rec(key_old, "Engine 1", "2026-01-01T00:00:00", 5, tgid=1061, tag="CFD", freq=851000000),
        rec(key_old, "en route", None, 6, tgid=1061, tag="CFD"),
    ]) + "\n")
    stats = import_jsonl(engine, str(f), str(media))
    assert stats == {"calls": 2, "transmissions": 5, "with_json": 1, "approx_offsets": 1, "stopped": False}
    with Session(engine) as s:
        exact = s.scalar(select(Call).where(Call.json_path == key_json))
        assert exact.start_time == pytest.approx(1794173976.881)
        assert exact.stop_time == pytest.approx(1794173983.590)
        assert [t.offset for t in exact.transmissions] == [0.0, 1.98, 3.42]   # from the call JSON
        assert exact.meta["talkgroup"] == 1027 and exact.system == "tacn"
        assert exact.text == "Adam copy" and exact.proc_s == 3.5 and exact.transcribed_at is None
        assert exact.audio_path == key_json[:-5] + ".wav"
        old = s.scalar(select(Call).where(Call.json_path == key_old))
        assert old.start_time == 1767225600.5      # from the file name
        assert old.meta is None and old.stop_time is None and old.tgid == 1061
        local = dt.datetime.fromisoformat("2026-01-01T00:00:00").timestamp()
        assert old.transmissions[0].offset == round(max(0.0, local - 1767225600.5), 3)
        assert old.transmissions[1].offset == 0.0  # no time: offset 0
        assert old.talkgroup.name == "CFD Dispatch"   # import_jsonl() loads talkgroups.tsv first
    # Again: nothing new.
    assert import_jsonl(engine, str(f), str(media))["calls"] == 0


def test_import_jsonl_with_a_different_split_uses_approximate_offsets(engine, tmp_path):
    media = tmp_path / "media"
    key = f"tacn/{CALL_45}.json"
    (media / "tacn").mkdir(parents=True)
    shutil.copy(os.path.join(TESTSET_CALLS, CALL_45 + ".json"), media / key)
    f = tmp_path / "t.jsonl"
    f.write_text(rec(key, "only one record", None) + "\n")  # the JSON splits into 3
    stats = import_jsonl(engine, str(f), str(media))
    assert (stats["with_json"], stats["approx_offsets"]) == (1, 1)


def test_import_jsonl_stops_after_a_batch_and_carries_on(engine, tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text("\n".join(rec(f"tacn/1027-{1000 + i}_851000000.0-call_{i}.json", f"t{i}", None) for i in range(5)) + "\n")
    seen = []
    stats = import_jsonl(engine, str(f), str(tmp_path), batch=2,
                                    progress=lambda n, total: seen.append((n, total)) or False)
    assert stats["stopped"] is True and stats["calls"] == 2 and seen == [(2, 5)]
    assert count(engine, Call) == 2
    stats = import_jsonl(engine, str(f), str(tmp_path), batch=2)
    assert stats["calls"] == 3 and stats["stopped"] is False
    assert count(engine, Call) == 5
