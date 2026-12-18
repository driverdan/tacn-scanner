"""db/engine.py: engines and their pragmas, and the one-time AUTOINCREMENT migration."""
import os
import sqlite3

import pytest
from conftest import add_call, count
from sqlalchemy import func, select, text
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable

from tacn_scanner.db import engine as db_engine
from tacn_scanner.db.engine import default_url, make_engine, migrate_autoincrement
from tacn_scanner.db.models import Base, Call, Transmission
from tacn_scanner.settings import DATA_DIR


def test_make_engine_file_creates_directories_tables_and_pragmas(tmp_path):
    path = tmp_path / "a" / "b" / "scanner.db"
    eng = make_engine(f"sqlite:///{path}")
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
    eng = make_engine(url)
    assert count(eng, Call) == 0
    eng.dispose()


def test_make_engine_sqlite_uri_form_is_not_treated_as_a_path(tmp_path, monkeypatch):
    path = tmp_path / "scanner.db"
    make_engine(f"sqlite:///{path}").dispose()
    calls = []
    monkeypatch.setattr(db_engine, "migrate_autoincrement", calls.append)
    make_engine(f"sqlite:///{path}").dispose()
    assert calls == [str(path)]                    # the plain form is a path: checked for the migration
    calls.clear()
    eng = make_engine(f"sqlite:///file:{path}?mode=ro&uri=true")
    assert count(eng, Call) == 0
    eng.dispose()
    assert calls == []                             # "file:...?mode=ro" isn't a path to migrate
    assert not (tmp_path / "file:").exists()


def test_make_engine_default_url_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SCANNER_DB_URL", f"sqlite:///{tmp_path}/env.db")
    make_engine().dispose()
    assert (tmp_path / "env.db").exists()
    monkeypatch.delenv("SCANNER_DB_URL")
    assert default_url() == "sqlite:///" + os.path.join(DATA_DIR, "scanner.db")


def old_schema_db(path):
    """A database as created before AUTOINCREMENT, with a few rows (ids with gaps)."""
    con = sqlite3.connect(path)
    d = sqlite_dialect.dialect()
    for table in Base.metadata.sorted_tables:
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
    eng = make_engine(f"sqlite:///{path}")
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
    migrate_autoincrement(path)          # missing: nothing happens
    assert not os.path.exists(path)
    make_engine(f"sqlite:///{path}").dispose()
    migrate_autoincrement(path)
    assert not os.path.exists(path + ".pre-autoincrement")


def test_make_engine_adds_pending_calls_to_an_existing_database(tmp_path):
    path = tmp_path / "old.db"
    url = "sqlite:///" + str(path)
    eng = make_engine(url)
    add_call(eng, 1027, 1000.0, [(0.0, 101, "one")], json_path="tacn/a.json")
    with eng.begin() as c:
        c.execute(text("DROP TABLE pending_calls"))   # as a database made before the table existed
    eng.dispose()
    eng = make_engine(url)
    with eng.connect() as c:
        names = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
        assert "pending_calls" in names
        assert c.execute(text("SELECT json_path FROM calls")).scalars().all() == ["tacn/a.json"]
    eng.dispose()
