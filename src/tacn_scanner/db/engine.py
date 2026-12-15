"""Opening the database: the URL, SQLite's settings, missing tables, and the one-time AUTOINCREMENT migration.

The database is SQLite by default ($SCANNER_DATA_DIR/scanner.db, in WAL mode so the API can read while
the transcriber writes); SCANNER_DB_URL takes any SQLAlchemy URL instead.
"""
import os
import sqlite3
import sys
import time

from sqlalchemy import create_engine, event, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateIndex, CreateTable

from tacn_scanner.db.models import Base
from tacn_scanner.settings import DATA_DIR


def default_url():
    return os.environ.get("SCANNER_DB_URL") or "sqlite:///" + os.path.join(DATA_DIR, "scanner.db")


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
