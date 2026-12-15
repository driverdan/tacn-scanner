"""Build a hand-labelled test set of radio transmissions and measure Whisper's word error rate on it.

  python -m tacn_scanner.evaluation COMMAND

  label --add 50        sample 50 more transmissions from the transcript database, then label them
  label                 label whatever is still unlabelled
  score --drafts        WER of the live transcripts saved at sampling time (no Whisper run)
  score                 re-transcribe the labelled clips with the current settings and report WER
  score --set vad_filter=False --name no-vad
  compare               all saved runs side by side, re-scored against the current labels

Clips are single transmissions, cut from trunk-recorder calls at the call JSON's freqList boundaries
(the same split the transcriber uses). Everything lives under testset/:
  calls/        copies of the sampled calls' WAV + JSON, so the set survives clearing logs/
  clips.jsonl   one line per sampled transmission: call, index, start/end, metadata, live transcript
  labels.jsonl  your labels, appended as you go; the newest line per clip wins
  results/      per-clip output of each score run, for comparing runs

Scoring lowercases, drops punctuation, turns number words into digits and splits digit strings into
single digits, so "10-8", "ten eight" and "1-0-8"... compare as "1 0 8". Don't worry about number
formatting when labelling.
"""
import argparse
import os

from tacn_scanner.evaluation.dataset import sample
from tacn_scanner.evaluation.labeling import label
from tacn_scanner.evaluation.scoring import compare, score
from tacn_scanner.settings import DATA_DIR, ROOT
from tacn_scanner.transcriber.prompts import PROMPTS_FILE


def main():
    ap = argparse.ArgumentParser(prog="python -m tacn_scanner.evaluation", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=os.path.join(ROOT, "testset"), help="test set directory")
    sub = ap.add_subparsers(dest="command", required=True)

    lp = sub.add_parser("label", help="label clips (optionally sampling more first)")
    lp.add_argument("--add", type=int, default=0, metavar="N", help="sample N more transmissions first")
    lp.add_argument("--blank", action="store_true",
                    help="start each prompt empty instead of prefilled with the live transcript (less anchoring)")
    lp.add_argument("--tr-dir", default=DATA_DIR, help="trunk-recorder output dir (media/; default: $SCANNER_DATA_DIR, "
                                                       "else logs/trunk-recorder)")
    lp.add_argument("--db", metavar="URL", help="transcript database (default: $SCANNER_DB_URL, else "
                                                "sqlite:///<tr-dir default>/scanner.db)")
    lp.add_argument("--min-dur", type=float, default=0.5, help="don't sample transmissions shorter than this")
    lp.add_argument("--seed", type=int, help="random seed for sampling")

    sp = sub.add_parser("score", help="report WER on the labelled clips")
    sp.add_argument("--drafts", action="store_true", help="score the saved live transcripts instead of running Whisper")
    sp.add_argument("--mode", choices=("call", "clip"), default="call",
                    help="call: whole call, split by word timestamps (as the transcriber does); "
                         "clip: each transmission alone")
    sp.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a faster-whisper transcribe() option, e.g. vad_filter=False (repeatable)")
    sp.add_argument("--model", default=os.environ.get("WHISPER_MODEL") or "large-v3")
    sp.add_argument("--device", choices=["auto", "gpu", "cpu"], default=os.environ.get("WHISPER_DEVICE") or "auto",
                    help="auto: the GPU if Whisper runs on it, else the CPU (default: $WHISPER_DEVICE, else auto)")
    sp.add_argument("--compute-type", help="default: float16 on a GPU, int8 on the CPU")
    sp.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 4) // 2))
    sp.add_argument("--beam-size", type=int, default=5)
    sp.add_argument("--prompt", help="one initial prompt for every clip (default: per talkgroup from --prompts)")
    sp.add_argument("--prompts", default=PROMPTS_FILE,
                    help="per-talkgroup prompts file (default: $SCANNER_CONFIG_DIR/prompts.json, else config/; "
                         "DEFAULT_PROMPT for all if it doesn't exist)")
    sp.add_argument("--context", type=int, default=0, metavar="N",
                    help="append the last N live lines from the clip's talkgroup to the prompt")
    sp.add_argument("--context-window", type=float, default=300.0, metavar="SEC",
                    help="only use context lines from this many seconds before the call")
    sp.add_argument("--min-dur", type=float, default=0.6, help="calls shorter than this get no transcript (as live)")
    sp.add_argument("--name", help="label for the results file")
    sp.add_argument("--show", type=int, default=10, help="how many worst clips to print")
    cp = sub.add_parser("compare", help="re-score saved runs against the current labels, side by side")
    cp.add_argument("files", nargs="*", help="results files (default: all in testset/results/)")
    args = ap.parse_args()

    os.makedirs(args.dir, exist_ok=True)
    if args.command == "label":
        if args.add:
            sample(args.dir, args.tr_dir, args.add, args.min_dur, args.seed, args.db)
        label(args.dir, args.blank)
    elif args.command == "compare":
        compare(args.dir, args.files)
    else:
        score(args.dir, args)
