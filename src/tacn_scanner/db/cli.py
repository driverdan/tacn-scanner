"""The scanner's transcript database, shared by the transcriber (writes) and the API (reads).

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

Run as a command (python -m tacn_scanner.db), it imports the old transcripts.jsonl (`import-jsonl`)
or reloads talkgroups.tsv (`talkgroups`); see --help.
"""
import argparse
import os
import sys

from sqlalchemy.orm import Session

from tacn_scanner.db.engine import make_engine
from tacn_scanner.db.import_jsonl import import_jsonl
from tacn_scanner.db.talkgroups import TALKGROUPS_FILE, sync_talkgroups
from tacn_scanner.settings import DATA_DIR


def main():
    ap = argparse.ArgumentParser(prog="python -m tacn_scanner.db", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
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
