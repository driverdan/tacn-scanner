"""The talkgroups table: loaded from config/talkgroups.tsv, plus a row for each unlisted talkgroup heard."""
import csv
import os

from sqlalchemy import select
from sqlalchemy.orm import Session

from tacn_scanner.db.models import Talkgroup
from tacn_scanner.settings import CONFIG_DIR

TALKGROUPS_FILE = os.path.join(CONFIG_DIR, "talkgroups.tsv")


def read_talkgroups(path=TALKGROUPS_FILE):
    """{tgid: (name, agency, category)} from talkgroups.tsv (tgid, name, agency, category; tab-separated,
    the last three optional). Missing file: {}."""
    out = {}
    try:
        with open(path) as f:
            for row in csv.reader(f, delimiter="\t"):
                if row and row[0].strip().isdigit():
                    row = [c.strip() for c in row] + [""] * 3
                    out[int(row[0])] = (row[1], row[2] or None, row[3].lower() or None)
    except FileNotFoundError:
        pass
    return out


def sync_talkgroups(session, path=TALKGROUPS_FILE):
    """Insert or update a talkgroups row for every talkgroup in `path`. Rows for talkgroups no longer
    listed are kept: calls refer to them."""
    tgs = read_talkgroups(path)
    existing = {t.tgid: t for t in session.scalars(select(Talkgroup))}
    for tgid, (name, agency, category) in tgs.items():
        t = existing.get(tgid)
        if t is None:
            session.add(Talkgroup(tgid=tgid, name=name, agency=agency, category=category))
        else:
            t.name, t.agency, t.category = name, agency, category
    return len(tgs)


def ensure_talkgroup(session, tgid, tag):
    """Make sure a talkgroups row exists for a talkgroup heard on the air (named by its tag)."""
    if session.get(Talkgroup, tgid) is None:
        session.add(Talkgroup(tgid=tgid, name=tag or str(tgid)))
        session.flush()


class TalkgroupSync:
    """Reloads talkgroups.tsv into the database whenever the file changes."""

    def __init__(self, engine, path=TALKGROUPS_FILE):
        self.engine, self.path, self.mtime = engine, path, None

    def check(self):
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            return
        if mtime != self.mtime:
            with Session(self.engine) as s, s.begin():
                n = sync_talkgroups(s, self.path)
            self.mtime = mtime
            return n
