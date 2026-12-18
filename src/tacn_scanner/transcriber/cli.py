"""Whisper transcription of trunk-recorder calls.

trunk-recorder writes one audio file plus one JSON per call under its captureDir
(<media>/<system>/YYYY/M/D/<tgid>-<epoch>_<freq>-call_N.{wav,json}); the JSON appears once the
call is over. This program watches for new call JSONs, transcribes the audio with
faster-whisper, and splits the text back into the call's transmissions (freqList/srcList)
using word timestamps, so each line carries the radio ID that spoke it.

With --archive-dir, each complete call is first copied (WAV, then JSON) to the media archive, the
permanent copy, and transcribed from there; the media dir is treated as temporary and only read. Calls
waiting to be transcribed are queued in the database, so a restart loses none, even if the media dir
has been pruned meanwhile. If the archive can't be reached, copying and transcription wait for it.

Each call goes into the database (db/: one calls row plus one transmissions row per
transmission, with talkgroup, radio ID, timing, word probabilities and the call's audio path), and
each transmission with text is printed as one line. Calls already in the database are never redone.

Runs as the `transcriber` service in compose.yaml (see docker/Dockerfile), or from the venv:
python -m tacn_scanner.transcriber.
SIGTERM/SIGINT finish the call in progress and exit 0.
"""
import argparse
import os
import signal
import sys

from tacn_scanner.settings import DATA_DIR
from tacn_scanner.transcriber.health import HEALTH_MAX_AGE, healthcheck
from tacn_scanner.transcriber.prompts import PROMPTS_FILE
from tacn_scanner.transcriber.service import Transcriber


def main():
    ap = argparse.ArgumentParser(prog="python -m tacn_scanner.transcriber", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--media-dir", default=os.path.join(DATA_DIR, "media"), help="trunk-recorder captureDir")
    ap.add_argument("--archive-dir", default=os.environ.get("SCANNER_ARCHIVE_DIR") or None, metavar="DIR",
                    help="media archive: copy each call from --media-dir there (the media dir is then only read) and "
                         "transcribe it from there; paths in the database are relative to it "
                         "(default: $SCANNER_ARCHIVE_DIR; empty or unset: no archive)")
    ap.add_argument("--db", default=None, metavar="URL",
                    help="SQLAlchemy database URL (default: $SCANNER_DB_URL, else sqlite:///<data dir>/scanner.db)")
    ap.add_argument("--backfill", action="store_true",
                    help="also transcribe calls recorded before startup (oldest first; new calls jump the queue)")
    ap.add_argument("--once", action="store_true", help="transcribe all pending calls, then exit (implies --backfill)")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between scans for new calls")
    ap.add_argument("--model", default=os.environ.get("WHISPER_MODEL") or "large-v3")
    ap.add_argument("--device", choices=["auto", "gpu", "cpu"], default=os.environ.get("WHISPER_DEVICE") or "auto",
                    help="auto: the GPU if Whisper runs on it, else the CPU; gpu: fail without one "
                         "(default: $WHISPER_DEVICE, else auto)")
    ap.add_argument("--compute-type", help="default: float16 on a GPU, int8 on the CPU")
    ap.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 4) // 2), help="CPU threads")
    ap.add_argument("--beam-size", type=int, default=5)
    ap.add_argument("--min-dur", type=float, default=0.6, help="skip calls shorter than this (seconds)")
    ap.add_argument("--prompt", help="one initial prompt for every talkgroup (default: per talkgroup from --prompts)")
    ap.add_argument("--prompts", default=PROMPTS_FILE,
                    help="per-talkgroup prompts (JSON, re-read when it changes; DEFAULT_PROMPT if missing)")
    ap.add_argument("--context", type=int, default=0, metavar="N",
                    help="append the last N lines heard on the same talkgroup to the prompt")
    ap.add_argument("--context-window", type=float, default=300.0, metavar="SEC",
                    help="only use context lines from the last SEC seconds")
    ap.add_argument("--color", choices=["auto", "always", "never"], default="auto",
                    help="color console lines by talkgroup (auto: when stdout is a terminal and NO_COLOR is unset)")
    ap.add_argument("--health-file", default=os.environ.get("SCANNER_HEALTH_FILE"), metavar="FILE",
                    help="touch FILE every few seconds while running (default: $SCANNER_HEALTH_FILE, else off)")
    ap.add_argument("--healthcheck", action="store_true",
                    help=f"exit 0 if the health file was touched in the last {HEALTH_MAX_AGE}s, else 1")
    args = ap.parse_args()
    if args.healthcheck:
        sys.exit(healthcheck(args.health_file))
    if args.once:
        args.backfill = True

    if not args.archive_dir:
        os.makedirs(args.media_dir, exist_ok=True)
    transcriber = Transcriber(args)
    signal.signal(signal.SIGTERM, transcriber.stop)
    signal.signal(signal.SIGINT, transcriber.stop)
    transcriber.run()
