"""scanner_db.py: engines and their pragmas, storing calls, talkgroups, call times, the import of the old
transcripts.jsonl, and the one-time AUTOINCREMENT migration."""
import datetime as dt
import json
import os
import shutil
import sqlite3
import time

import pytest
from conftest import CALL_45, TESTSET_CALLS, add_call
from sqlalchemy import func, select, text
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

import scanner_db
from scanner_db import Call, Talkgroup, Transmission


def count(engine, model):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(model))


# ---------------------------------------------------------------- make_engine()

def test_make_engine_file_creates_directories_tables_and_pragmas(tmp_path):
    path = tmp_path / "a" / "b" / "scanner.db"
    eng = scanner_db.make_engine(f"sqlite:///{path}")
    with eng.connect() as c:
        assert c.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert c.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert c.execute(text("PRAGMA busy_timeout")).scalar() == 30000
        assert c.execute(text("PRAGMA synchronous")).scalar() == 1  # NORMAL
        tables = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))}
    assert {"talkgroups", "calls", "transmissions"} <= tables
    eng.dispose()
    assert path.exists()


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:"])
def test_make_engine_in_memory(url):
    eng = scanner_db.make_engine(url)
    assert count(eng, Call) == 0
    eng.dispose()


def test_make_engine_sqlite_uri_form_is_not_treated_as_a_path(tmp_path, monkeypatch):
    path = tmp_path / "scanner.db"
    scanner_db.make_engine(f"sqlite:///{path}").dispose()
    calls = []
    monkeypatch.setattr(scanner_db, "migrate_autoincrement", calls.append)
    eng = scanner_db.make_engine(f"sqlite:///file:{path}?mode=ro&uri=true")
    assert count(eng, Call) == 0
    eng.dispose()
    assert calls == []                             # "file:...?mode=ro" isn't a path to migrate
    assert not (tmp_path / "file:").exists()


def test_make_engine_default_url_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SCANNER_DB_URL", f"sqlite:///{tmp_path}/env.db")
    scanner_db.make_engine().dispose()
    assert (tmp_path / "env.db").exists()
    monkeypatch.delenv("SCANNER_DB_URL")
    assert scanner_db.default_url() == "sqlite:///" + os.path.join(scanner_db.DATA_DIR, "scanner.db")


# ---------------------------------------------------------------- save_call()

def test_save_call_stores_the_call_with_its_transmissions_once(engine):
    cid = add_call(engine, 1027, 1000.0, [(0.0, 101, "one"), (1.5, 202, "two")], tag="CPD A",
                   json_path="tacn/x-call_1.json")
    with Session(engine) as s:
        c = s.get(Call, cid)
        assert [(t.idx, t.rid, t.text) for t in c.transmissions] == [(0, 101, "one"), (1, 202, "two")]
        assert c.talkgroup.name == "CPD A"         # a talkgroup heard first gets a row named by its tag
    dup = Call(json_path="tacn/x-call_1.json", audio_path="x.wav", tgid=1027, start_time=1.0)
    assert scanner_db.save_call(engine, dup, [Transmission(idx=0, tgid=1027, start_time=1.0, offset=0.0)]) is False
    assert (count(engine, Call), count(engine, Transmission)) == (1, 2)
    assert scanner_db.done_calls(engine) == {"tacn/x-call_1.json"}


def test_save_call_is_one_transaction(engine):
    bad = Transmission(idx=None, tgid=1027, start_time=1.0, offset=0.0)  # idx can't be NULL
    call = Call(json_path="tacn/bad.json", audio_path="bad.wav", tgid=1027, start_time=1.0)
    with pytest.raises(IntegrityError):
        scanner_db.save_call(engine, call, [Transmission(idx=0, tgid=1027, start_time=1.0, offset=0.0), bad])
    assert (count(engine, Call), count(engine, Transmission), count(engine, Talkgroup)) == (0, 0, 0)


def test_ensure_talkgroup_names_unknown_talkgroups(engine):
    with Session(engine) as s, s.begin():
        scanner_db.ensure_talkgroup(s, 5, "")
        scanner_db.ensure_talkgroup(s, 6, "Tag")
        s.add(Talkgroup(tgid=7, name="Listed"))
        s.flush()
        scanner_db.ensure_talkgroup(s, 7, "Other tag")
    with Session(engine) as s:
        assert [(t.tgid, t.name) for t in s.scalars(select(Talkgroup).order_by(Talkgroup.tgid))] == [
            (5, "5"), (6, "Tag"), (7, "Listed")]


# ---------------------------------------------------------------- talkgroups

def test_read_talkgroups(tmp_path):
    f = tmp_path / "tg.tsv"
    f.write_text("# tgid\tname\n1027\tCPD A\tChattanooga PD\tLAW\n 1061 \t CFD \t\tfire\n1401\tUTC\nbad\tx\n\n")
    assert scanner_db.read_talkgroups(str(f)) == {
        1027: ("CPD A", "Chattanooga PD", "law"), 1061: ("CFD", None, "fire"), 1401: ("UTC", None, None)}
    assert scanner_db.read_talkgroups(str(tmp_path / "missing")) == {}


def test_sync_talkgroups_updates_and_keeps_unlisted_rows(engine, tmp_path):
    f = tmp_path / "tg.tsv"
    f.write_text("1\tOne\tA\tlaw\n2\tTwo\tB\tfire\n")
    with Session(engine) as s, s.begin():
        s.add(Talkgroup(tgid=2, name="old"))
        s.add(Talkgroup(tgid=3, name="Heard"))
        s.flush()
        assert scanner_db.sync_talkgroups(s, str(f)) == 2
    with Session(engine) as s:
        rows = [(t.tgid, t.name, t.agency, t.category) for t in s.scalars(select(Talkgroup).order_by(Talkgroup.tgid))]
    assert rows == [(1, "One", "A", "law"), (2, "Two", "B", "fire"), (3, "Heard", None, None)]


def test_talkgroup_sync_reloads_when_the_file_changes(engine, tmp_path):
    f = tmp_path / "tg.tsv"
    sync = scanner_db.TalkgroupSync(engine, str(f))
    assert sync.check() is None                    # no file yet
    f.write_text("1\tOne\n")
    assert sync.check() == 1
    assert sync.check() is None                    # unchanged
    f.write_text("1\tUno\n2\tTwo\n")
    os.utime(f, (time.time() + 5, time.time() + 5))
    assert sync.check() == 2
    with Session(engine) as s:
        assert s.get(Talkgroup, 1).name == "Uno"


# ---------------------------------------------------------------- call times

@pytest.mark.parametrize(("call", "start", "stop"), [
    ({"start_time": 100, "start_time_ms": 100250, "stop_time": 105, "stop_time_ms": 105500}, 100.25, 105.5),
    ({"start_time": 100, "stop_time": 105}, 100.0, 105.0),
    ({"start_time": 100, "stop_time_ms": 0, "stop_time": 0}, 100.0, None),
    ({}, 0.0, None),
    ({"start_time": 100, "stop_time": None}, 100.0, None),
])
def test_call_times(call, start, stop):
    assert scanner_db.call_start_time(call) == start
    assert scanner_db.call_stop_time(call) == stop


# ---------------------------------------------------------------- transcripts.jsonl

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
    calls = scanner_db._jsonl_calls(str(f))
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
    stats = scanner_db.import_jsonl(engine, str(f), str(media))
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
    assert scanner_db.import_jsonl(engine, str(f), str(media))["calls"] == 0


def test_import_jsonl_with_a_different_split_uses_approximate_offsets(engine, tmp_path):
    media = tmp_path / "media"
    key = f"tacn/{CALL_45}.json"
    (media / "tacn").mkdir(parents=True)
    shutil.copy(os.path.join(TESTSET_CALLS, CALL_45 + ".json"), media / key)
    f = tmp_path / "t.jsonl"
    f.write_text(rec(key, "only one record", None) + "\n")  # the JSON splits into 3
    stats = scanner_db.import_jsonl(engine, str(f), str(media))
    assert (stats["with_json"], stats["approx_offsets"]) == (1, 1)


def test_import_jsonl_stops_after_a_batch_and_carries_on(engine, tmp_path):
    f = tmp_path / "t.jsonl"
    f.write_text("\n".join(rec(f"tacn/1027-{1000 + i}_851000000.0-call_{i}.json", f"t{i}", None) for i in range(5)) + "\n")
    seen = []
    stats = scanner_db.import_jsonl(engine, str(f), str(tmp_path), batch=2,
                                    progress=lambda n, total: seen.append((n, total)) or False)
    assert stats["stopped"] is True and stats["calls"] == 2 and seen == [(2, 5)]
    assert count(engine, Call) == 2
    stats = scanner_db.import_jsonl(engine, str(f), str(tmp_path), batch=2)
    assert stats["calls"] == 3 and stats["stopped"] is False
    assert count(engine, Call) == 5


def test_transcript_records(engine):
    add_call(engine, 1027, 1000.0, [(0.0, 101, "one"), (1.0, None, "")], json_path="tacn/a.json", tag="CPD")
    recs = list(scanner_db.transcript_records(engine))
    assert [(r["call"], r["text"], r["rid"], r["tag"], r["wav"]) for r in recs] == [
        ("tacn/a.json", "one", 101, "CPD", "tacn/a.wav"), ("tacn/a.json", "", None, "CPD", "tacn/a.wav")]
    assert recs[1]["words"] == []


# ---------------------------------------------------------------- migrate_autoincrement()

def old_schema_db(path):
    """A database as created before AUTOINCREMENT, with a few rows (ids with gaps)."""
    con = sqlite3.connect(path)
    d = sqlite_dialect.dialect()
    for table in scanner_db.Base.metadata.sorted_tables:
        con.execute(str(CreateTable(table).compile(dialect=d)).replace("AUTOINCREMENT", ""))
        for ix in table.indexes:
            con.execute(str(CreateIndex(ix).compile(dialect=d)))
    con.execute("INSERT INTO talkgroups (tgid, name) VALUES (1027, 'CPD A')")
    for cid in (1, 5, 9):
        con.execute("INSERT INTO calls (id, json_path, audio_path, audio_type, tgid, talkgroup_tag, start_time, "
                    "emergency, text) VALUES (?, ?, 'a.wav', 'wav', 1027, '', ?, 0, 'x')", (cid, f"c{cid}.json", cid))
        for k in range(2):
            con.execute("INSERT INTO transmissions (id, call_id, idx, tgid, start_time, offset, text) "
                        "VALUES (?, ?, ?, 1027, ?, 0, 'x')", (cid * 10 + k, cid, k, cid))
    con.commit()
    con.close()


def schema(path):
    con = sqlite3.connect(path)
    try:
        return dict(con.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    finally:
        con.close()


def test_migrate_autoincrement_keeps_rows_ids_and_indexes(tmp_path):
    path = str(tmp_path / "scanner.db")
    old_schema_db(path)
    before = schema(path)
    assert "AUTOINCREMENT" not in before["calls"]
    eng = scanner_db.make_engine(f"sqlite:///{path}")
    after = schema(path)
    assert "AUTOINCREMENT" in after["calls"] and "AUTOINCREMENT" in after["transmissions"]
    assert {n for n in after if n.startswith("ix_")} == {n for n in before if n.startswith("ix_")}
    assert '"_old_' not in after["transmissions"] and "REFERENCES calls" in after["transmissions"]
    with Session(eng) as s:
        assert s.scalars(select(Call.id).order_by(Call.id)).all() == [1, 5, 9]
        assert s.scalars(select(Transmission.id).order_by(Transmission.id)).all() == [10, 11, 50, 51, 90, 91]
        assert s.get(Call, 5).transmissions[1].id == 51
        assert s.execute(text("PRAGMA foreign_key_check")).all() == []
    # The point of it: the newest id isn't reused after its row is deleted.
    with Session(eng) as s, s.begin():
        s.delete(s.get(Call, 9))
    new = add_call(eng, 1027, 2000.0, [(0.0, 1, "new")])
    assert new == 10
    with Session(eng) as s:
        assert s.scalar(select(func.max(Transmission.id))) == 92
    eng.dispose()
    # The backup is the old database.
    backup = path + ".pre-autoincrement"
    assert "AUTOINCREMENT" not in schema(backup)["calls"]
    con = sqlite3.connect(backup)
    assert con.execute("SELECT count(*) FROM transmissions").fetchone()[0] == 6
    con.close()
    assert [p.name for p in tmp_path.iterdir() if ".pre-autoincrement." in p.name] == []  # no temp copy left


def test_migrate_autoincrement_is_a_no_op_on_a_current_or_missing_database(tmp_path):
    path = str(tmp_path / "scanner.db")
    scanner_db.migrate_autoincrement(path)          # missing: nothing happens
    assert not os.path.exists(path)
    scanner_db.make_engine(f"sqlite:///{path}").dispose()
    scanner_db.migrate_autoincrement(path)
    assert not os.path.exists(path + ".pre-autoincrement")
