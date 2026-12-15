"""db/talkgroups.py: loading talkgroups.tsv and keeping the table in step with it."""
import os
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from tacn_scanner.db.models import Talkgroup
from tacn_scanner.db.talkgroups import TalkgroupSync, ensure_talkgroup, read_talkgroups, sync_talkgroups


def test_ensure_talkgroup_names_unknown_talkgroups(engine):
    with Session(engine) as s, s.begin():
        ensure_talkgroup(s, 5, "")
        ensure_talkgroup(s, 6, "Tag")
        s.add(Talkgroup(tgid=7, name="Listed"))
        s.flush()
        ensure_talkgroup(s, 7, "Other tag")
    with Session(engine) as s:
        assert [(t.tgid, t.name) for t in s.scalars(select(Talkgroup).order_by(Talkgroup.tgid))] == [
            (5, "5"), (6, "Tag"), (7, "Listed")]


def test_read_talkgroups(tmp_path):
    f = tmp_path / "tg.tsv"
    f.write_text("# tgid\tname\n1027\tCPD A\tChattanooga PD\tLAW\n 1061 \t CFD \t\tfire\n1401\tUTC\nbad\tx\n\n")
    assert read_talkgroups(str(f)) == {
        1027: ("CPD A", "Chattanooga PD", "law"), 1061: ("CFD", None, "fire"), 1401: ("UTC", None, None)}
    assert read_talkgroups(str(tmp_path / "missing")) == {}


def test_sync_talkgroups_updates_and_keeps_unlisted_rows(engine, tmp_path):
    f = tmp_path / "tg.tsv"
    f.write_text("1\tOne\tA\tlaw\n2\tTwo\tB\tfire\n")
    with Session(engine) as s, s.begin():
        s.add(Talkgroup(tgid=2, name="old"))
        s.add(Talkgroup(tgid=3, name="Heard"))
        s.flush()
        assert sync_talkgroups(s, str(f)) == 2
    with Session(engine) as s:
        rows = [(t.tgid, t.name, t.agency, t.category) for t in s.scalars(select(Talkgroup).order_by(Talkgroup.tgid))]
    assert rows == [(1, "One", "A", "law"), (2, "Two", "B", "fire"), (3, "Heard", None, None)]


def test_talkgroup_sync_reloads_when_the_file_changes(engine, tmp_path):
    f = tmp_path / "tg.tsv"
    sync = TalkgroupSync(engine, str(f))
    assert sync.check() is None                    # no file yet
    f.write_text("1\tOne\n")
    assert sync.check() == 1
    assert sync.check() is None                    # unchanged
    f.write_text("1\tUno\n2\tTwo\n")
    os.utime(f, (time.time() + 5, time.time() + 5))
    assert sync.check() == 2
    with Session(engine) as s:
        assert s.get(Talkgroup, 1).name == "Uno"
