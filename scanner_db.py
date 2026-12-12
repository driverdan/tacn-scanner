#!/usr/bin/env python3
"""The scanner's transcript database, shared by tr_transcriber.py (writes) and api.py (reads).

Tables:
  talkgroups     one row per talkgroup: name, agency and category (law, fire, ems, ...), from
                 config/talkgroups.tsv; talkgroups heard but not listed there get a row named by
                 trunk-recorder's tag
  calls          one row per transcribed call: talkgroup, times, frequency, the call's audio and
                 JSON (paths relative to trunk-recorder's media dir), transcription model and time,
                 and trunk-recorder's whole call JSON (`meta`)
  transmissions  one row per transmission in a call: radio ID, offset into the call's audio,
                 duration, text and per-word probabilities

Times are Unix epoch seconds (float). The database is SQLite by default
($SCANNER_DATA_DIR/scanner.db, in WAL mode so the API can read while the transcriber writes);
SCANNER_DB_URL takes any SQLAlchemy URL instead.

Run as a script, it imports the old transcripts.jsonl (`import-jsonl`) or reloads talkgroups.tsv
(`talkgroups`); see --help.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text, create_engine, event, make_url, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship
from sqlalchemy.schema import CreateIndex, CreateTable

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.environ.get("SCANNER_CONFIG_DIR") or os.path.join(ROOT, "config")
DATA_DIR = os.environ.get("SCANNER_DATA_DIR") or os.path.join(ROOT, "logs", "trunk-recorder")
TALKGROUPS_FILE = os.path.join(CONFIG_DIR, "talkgroups.tsv")


def default_url():
    return os.environ.get("SCANNER_DB_URL") or "sqlite:///" + os.path.join(DATA_DIR, "scanner.db")


class Base(DeclarativeBase):
    pass


class Talkgroup(Base):
    __tablename__ = "talkgroups"
    tgid: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(128), default="")
    agency: Mapped[str | None] = mapped_column(String(128), index=True)
    category: Mapped[str | None] = mapped_column(String(32), index=True)


class Call(Base):
    __tablename__ = "calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    json_path: Mapped[str] = mapped_column(String(512), unique=True)  # relative to the media dir
    audio_path: Mapped[str] = mapped_column(String(512))              # relative to the media dir
    audio_type: Mapped[str] = mapped_column(String(16), default="wav")
    system: Mapped[str | None] = mapped_column(String(64))            # trunk-recorder's short_name
    tgid: Mapped[int] = mapped_column(ForeignKey("talkgroups.tgid"))
    talkgroup_tag: Mapped[str] = mapped_column(String(128), default="")  # as trunk-recorder recorded it
    start_time: Mapped[float] = mapped_column(Float, index=True)
    stop_time: Mapped[float | None] = mapped_column(Float)
    duration: Mapped[float | None] = mapped_column(Float)            # of the audio file, seconds
    freq: Mapped[int | None] = mapped_column(Integer)
    emergency: Mapped[bool] = mapped_column(Boolean, default=False)
    text: Mapped[str] = mapped_column(Text, default="")              # the call's transmissions, joined
    model: Mapped[str | None] = mapped_column(String(64))
    device: Mapped[str | None] = mapped_column(String(16))           # where Whisper ran: cpu or cuda
    proc_s: Mapped[float | None] = mapped_column(Float)              # transcription time
    transcribed_at: Mapped[float | None] = mapped_column(Float)
    meta: Mapped[dict | None] = mapped_column(JSON)                  # trunk-recorder's call JSON

    talkgroup: Mapped[Talkgroup] = relationship(lazy="joined")
    transmissions: Mapped[list["Transmission"]] = relationship(
        back_populates="call", order_by="Transmission.idx", cascade="all, delete-orphan")

    # AUTOINCREMENT: ids are never reused, even after the newest rows are deleted (the API's live feed
    # follows ids). migrate_autoincrement() converts tables created before it.
    __table_args__ = (Index("ix_calls_tgid_start", "tgid", "start_time"), {"sqlite_autoincrement": True})


class Transmission(Base):
    __tablename__ = "transmissions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    call_id: Mapped[int] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), index=True)
    idx: Mapped[int] = mapped_column(Integer)                        # position in the call, from 0
    tgid: Mapped[int] = mapped_column(Integer)                       # the call's, copied for fast filtering
    start_time: Mapped[float] = mapped_column(Float, index=True)     # call start + offset
    offset: Mapped[float] = mapped_column(Float)                     # seconds into the call's audio
    duration: Mapped[float | None] = mapped_column(Float)
    rid: Mapped[int | None] = mapped_column(Integer, index=True)     # radio ID, if known
    freq: Mapped[int | None] = mapped_column(Integer)
    error_count: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text, default="")
    words: Mapped[list | None] = mapped_column(JSON)                 # [[word, probability], ...]

    call: Mapped[Call] = relationship(back_populates="transmissions")

    __table_args__ = (Index("ix_transmissions_tgid_start", "tgid", "start_time"), {"sqlite_autoincrement": True})


AUTOINCREMENT_TABLES = ("calls", "transmissions")  # in this order: transmissions refers to calls


def migrate_autoincrement(path):
    """Rebuild calls and transmissions with AUTOINCREMENT if they were created without it, keeping every
    row and id. SQLite can't add AUTOINCREMENT to an existing table, so each one is renamed, created
    anew from the models (indexes too), copied and dropped, all in one transaction. A copy of the
    database is written next to it first (<name>.pre-autoincrement). Safe to run from both processes at
    once: the second waits for the first, then finds nothing to do."""
    if not os.path.exists(path):
        return
    from sqlalchemy.dialects import sqlite as dialect

    def pending(con):
        return [t for t in AUTOINCREMENT_TABLES
                if (row := con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                                       (t,)).fetchone())
                and "AUTOINCREMENT" not in row[0].upper()]

    con = sqlite3.connect(path, timeout=600, isolation_level=None)
    try:
        if not pending(con):
            return
        # The backup first, outside any write transaction (VACUUM INTO can't run in one). Written under a
        # temporary name and linked into place, so if both processes get here, the first copy wins.
        backup = path + ".pre-autoincrement"
        if not os.path.exists(backup):
            tmp = f"{backup}.{os.getpid()}"
            con.execute("VACUUM INTO ?", (tmp,))
            try:
                os.link(tmp, backup)
            except FileExistsError:
                pass
            os.unlink(tmp)
        con.execute("PRAGMA foreign_keys = OFF")       # only takes effect outside a transaction
        con.execute("PRAGMA legacy_alter_table = ON")  # renaming calls mustn't rewrite transmissions' reference
        con.execute("BEGIN IMMEDIATE")
        todo = pending(con)  # again, now that we hold the write lock: the other process may have done it
        if not todo:
            con.execute("ROLLBACK")
            return
        print(f"{path}: rebuilding {', '.join(todo)} with AUTOINCREMENT (copy saved as {backup})", file=sys.stderr)
        for name in todo:
            table = Base.metadata.tables[name]
            old = f"_old_{name}"
            for (ix,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ? "
                                     "AND sql IS NOT NULL", (name,)).fetchall():
                con.execute(f'DROP INDEX "{ix}"')
            con.execute(f'ALTER TABLE "{name}" RENAME TO "{old}"')
            con.execute(str(CreateTable(table).compile(dialect=dialect.dialect())))
            for ix in table.indexes:
                con.execute(str(CreateIndex(ix).compile(dialect=dialect.dialect())))
            have = {r[1] for r in con.execute(f'PRAGMA table_info("{old}")')}
            cols = ", ".join(f'"{c.name}"' for c in table.columns if c.name in have)
            con.execute(f'INSERT INTO "{name}" ({cols}) SELECT {cols} FROM "{old}" ORDER BY id')
            con.execute(f'DROP TABLE "{old}"')
        if bad := con.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError(f"foreign key check failed after the rebuild: {bad[:5]}")
        con.execute("COMMIT")
        print(f"{path}: rebuilt {', '.join(todo)} with AUTOINCREMENT", file=sys.stderr)
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def make_engine(url=None):
    """An engine for `url` (default_url()), with the tables created if they don't exist yet."""
    url = make_url(url or default_url())
    # A file database (not :memory:, and not a sqlite3 "file:" URI, whose database part isn't a plain path).
    if url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:") and not url.query.get("uri"):
        os.makedirs(os.path.dirname(os.path.abspath(url.database)), exist_ok=True)
        migrate_autoincrement(url.database)
    engine = create_engine(url)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def _pragmas(conn, _record):
            cur = conn.cursor()
            cur.execute("PRAGMA busy_timeout = 30000")  # wait for the other process's write, not fail
            cur.execute("PRAGMA journal_mode = WAL")    # readers don't block the writer, or the reverse
            cur.execute("PRAGMA synchronous = NORMAL")
            cur.execute("PRAGMA foreign_keys = ON")
            cur.close()
    for attempt in range(5):
        try:
            Base.metadata.create_all(engine)
            break
        except OperationalError:  # the API and the transcriber creating the tables at the same moment
            if attempt == 4:
                raise
            time.sleep(1)
    return engine


# ---------------------------------------------------------------- talkgroups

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


# ---------------------------------------------------------------- calls

def call_start_time(call):
    """A trunk-recorder call JSON's start, epoch seconds: start_time_ms if it has one, else start_time."""
    return call.get("start_time_ms", call.get("start_time", 0) * 1000) / 1000


def call_stop_time(call):
    """A call JSON's stop, epoch seconds, like call_start_time(); None if it has neither (or only zeros)."""
    return (call.get("stop_time_ms") or (call.get("stop_time") or 0) * 1000) / 1000 or None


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
    duration, model, ...), in call order. For testset.py."""
    with Session(engine) as s:
        rows = s.execute(select(Transmission, Call).join(Call).order_by(Call.start_time, Call.id, Transmission.idx))
        for t, c in rows:
            yield {
                "time": dt.datetime.fromtimestamp(t.start_time).isoformat(timespec="seconds"),
                "duration": t.duration, "tgid": c.tgid, "tag": c.talkgroup_tag, "rid": t.rid, "freq": t.freq,
                "text": t.text, "words": t.words or [], "model": c.model, "proc_s": c.proc_s,
                "error_count": t.error_count, "call": c.json_path, "wav": c.audio_path,
            }


# ---------------------------------------------------------------- import of transcripts.jsonl

_KEY = re.compile(r"(\d+)-(\d+(?:\.\d+)?)_(\d+(?:\.\d+)?)-call_\d+\.json$")


def _jsonl_calls(path):
    """[(call key, [records])] from a transcripts.jsonl. A call's records are written together, so if a
    call appears in more than one run of lines, the last run wins."""
    runs, key, cur = {}, None, []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue  # a line cut short by a crash
            k = r.get("call") if isinstance(r, dict) else None
            if not k:
                continue
            if k != key:
                if key is not None:
                    runs.pop(key, None)
                    runs[key] = cur
                key, cur = k, []
            cur.append(r)
    if key is not None:
        runs.pop(key, None)
        runs[key] = cur
    return list(runs.items())


def import_jsonl(engine, path, media_dir, batch=500, progress=None):
    """Import the calls in an old transcripts.jsonl that aren't in the database yet. Each call's JSON
    is read from `media_dir` when it is still there (exact transmission offsets and the full metadata);
    otherwise the call's start comes from its file name and offsets from the records' whole-second times.
    `progress(done, total)` is called after every committed batch; if it returns False the import stops
    there (stats["stopped"] is then True), and running it again carries on."""
    from tr_transcriber import load_call, transmissions  # here, not at the top: it needs numpy, which the API image lacks

    done = done_calls(engine)
    calls = [(k, recs) for k, recs in _jsonl_calls(path) if k not in done]
    print(f"{path}: {len(calls)} calls to import ({len(done)} already in the database)", file=sys.stderr)
    stats = {"calls": 0, "transmissions": 0, "with_json": 0, "approx_offsets": 0, "stopped": False}
    with Session(engine) as s:
        sync_talkgroups(s)
        s.commit()
        known = set(s.scalars(select(Talkgroup.tgid)))
        for n, (key, recs) in enumerate(calls, 1):
            m = _KEY.search(key)
            meta = None
            try:
                meta = load_call(os.path.join(media_dir, key))
            except (OSError, ValueError):
                pass
            r0 = recs[0]
            tgid = (meta or {}).get("talkgroup") or r0.get("tgid") or (int(m.group(1)) if m else 0)
            tag = (meta or {}).get("talkgroup_tag") or r0.get("tag") or ""
            if meta:
                t_call = call_start_time(meta)
            elif m:
                t_call = float(m.group(2))
            else:
                t_call = dt.datetime.fromisoformat(r0["time"]).timestamp()
            exact = transmissions(meta) if meta else None
            if exact is not None and len(exact) != len(recs):
                exact = None  # transcribed with an older split: indexes don't line up
            stats["with_json"] += meta is not None
            stats["approx_offsets"] += exact is None
            txs = []
            for i, r in enumerate(recs):
                if exact:
                    offset = exact[i][0]
                else:
                    offset = max(0.0, dt.datetime.fromisoformat(r["time"]).timestamp() - t_call) if r.get("time") else 0.0
                txs.append(Transmission(
                    idx=i, tgid=tgid, start_time=t_call + offset, offset=round(offset, 3), duration=r.get("duration"),
                    rid=r.get("rid"), freq=r.get("freq"), error_count=r.get("error_count"),
                    text=r.get("text") or "", words=r.get("words") or []))
            if tgid not in known:
                s.add(Talkgroup(tgid=tgid, name=tag or str(tgid)))
                known.add(tgid)
            last = recs[-1]
            s.add(Call(
                json_path=key, audio_path=key[:-len(".json")] + ".wav", system=(meta or {}).get("short_name")
                or key.split("/", 1)[0], tgid=tgid, talkgroup_tag=tag, start_time=t_call,
                stop_time=call_stop_time(meta) if meta else None,
                duration=(txs[-1].offset + (last.get("duration") or 0)) if txs else None,
                freq=(meta or {}).get("freq") or r0.get("freq"), emergency=bool((meta or {}).get("emergency")),
                text=" ".join(t.text for t in txs if t.text), model=r0.get("model"), proc_s=r0.get("proc_s"),
                meta=meta, transmissions=txs))
            stats["calls"] += 1
            stats["transmissions"] += len(txs)
            if n % batch == 0:
                s.commit()
                if progress and progress(n, len(calls)) is False:
                    stats["stopped"] = True
                    return stats
        s.commit()
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help="SQLAlchemy URL (default: $SCANNER_DB_URL, else "
                                               "sqlite:///$SCANNER_DATA_DIR/scanner.db)")
    sub = ap.add_subparsers(dest="command", required=True)
    ip = sub.add_parser("import-jsonl", help="import an old transcripts.jsonl (calls already imported are skipped)")
    ip.add_argument("file", nargs="?", default=os.path.join(DATA_DIR, "transcripts.jsonl"))
    ip.add_argument("--media-dir", default=os.path.join(DATA_DIR, "media"),
                    help="trunk-recorder's captureDir, to read the call JSONs from")
    sub.add_parser("talkgroups", help="reload config/talkgroups.tsv into the database")
    args = ap.parse_args()

    engine = make_engine(args.db)
    if args.command == "import-jsonl":
        stats = import_jsonl(engine, args.file, args.media_dir,
                             progress=lambda n, total: print(f"  {n}/{total} calls", file=sys.stderr))
        print(f"imported {stats['calls']} calls, {stats['transmissions']} transmissions; "
              f"{stats['with_json']} with their call JSON, {stats['approx_offsets']} with offsets from "
              f"whole-second times", file=sys.stderr)
    else:
        with Session(engine) as s, s.begin():
            print(f"{sync_talkgroups(s)} talkgroups loaded from {TALKGROUPS_FILE}", file=sys.stderr)


if __name__ == "__main__":
    main()
