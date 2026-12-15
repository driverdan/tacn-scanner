"""Scoring transcripts against the labels: normalizing text, aligning words, running Whisper, comparing runs."""
import ast
import collections
import datetime as dt
import glob
import json
import os
import re
import sys
import time

import numpy as np

from tacn_scanner.calls import load_call, transmissions
from tacn_scanner.evaluation.dataset import SR, CallAudio, latest_labels, read_jsonl
from tacn_scanner.transcriber.prompts import Prompts
from tacn_scanner.transcriber.text import clean_text, split_words
from tacn_scanner.transcriber.whisper import load_model, transcribe

_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_ALIASES = {"okay": "ok", "xray": "x ray", "alright": "all right", "cellphone": "cell phone",
            "enroute": "en route", "nought": "0"}


def _small_number(toks, i):
    """Parse 'twenty six' / 'nine' / 'fifteen' at toks[i] -> (value, next index), or (None, i)."""
    w = toks[i]
    if w in _TENS:
        if i + 1 < len(toks) and 0 < _UNITS.get(toks[i + 1], 0) < 10:
            return _TENS[w] + _UNITS[toks[i + 1]], i + 2
        return _TENS[w], i + 1
    if w in _UNITS:
        return _UNITS[w], i + 1
    return None, i


def normalize(text):
    """Word list for WER: lowercase, no punctuation, number words -> digits, digit strings split per digit."""
    t = re.sub(r"\[[^\]]*\]", " ", text.lower())
    t = re.sub(r"[^a-z0-9' ]+", " ", t.replace("-", " "))
    toks = [a for w in t.split() for a in _ALIASES.get(w.strip("'"), w.strip("'")).split()]
    nums, i = [], 0
    while i < len(toks):
        v, j = _small_number(toks, i)
        if v is not None:
            if j < len(toks) and toks[j] == "hundred" and v < 10:  # "three hundred (and) eight"
                v, j = v * 100, j + 1
                k = j + 1 if j < len(toks) and toks[j] == "and" else j
                if k < len(toks):
                    rest, k2 = _small_number(toks, k)
                    if rest is not None and rest < 100:
                        v, j = v + rest, k2
            nums.append(str(v))
            i = j
        else:
            nums.append(toks[i])
            i += 1
    for i, w in enumerate(nums):  # "oh" is a zero only next to other digits: "six oh eight"
        if w == "oh" and any(0 <= k < len(nums) and nums[k].isdigit() for k in (i - 1, i + 1)):
            nums[i] = "0"
    return [c for w in nums for c in (list(w) if w.isdigit() else [w]) if c]


def align(ref, hyp):
    """Word-level edit counts (substitutions, deletions, insertions)."""
    n, m = len(ref), len(hyp)
    d = np.zeros((n + 1, m + 1), dtype=np.int32)
    d[:, 0], d[0, :] = np.arange(n + 1), np.arange(m + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1, d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    s = dl = ins = 0
    i, j = n, m
    while i or j:
        if i and j and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            s += ref[i - 1] != hyp[j - 1]
            i, j = i - 1, j - 1
        elif i and d[i, j] == d[i - 1, j] + 1:
            dl, i = dl + 1, i - 1
        else:
            ins, j = ins + 1, j - 1
    return s, dl, ins


def parse_sets(items):
    out = {}
    for item in items:
        k, sep, v = item.partition("=")
        if not sep:
            sys.exit(f"--set expects key=value, got {item!r}")
        try:
            out[k] = ast.literal_eval(v)
        except (ValueError, SyntaxError):
            out[k] = v
    return out


def progress(msg):
    if sys.stderr.isatty():
        print(f"\r  {msg}", end="", file=sys.stderr, flush=True)


def run_whisper(d, clips, args):
    """{clip id: hypothesis} from transcribing the labelled clips with the given settings."""
    overrides = parse_sets(args.set)
    prompts = Prompts(None if args.prompt is not None else args.prompts, args.context, args.context_window)
    if args.prompt is not None:
        prompts.default = args.prompt

    def prompt_for(c, same_call=False):
        """The clip's talkgroup prompt plus live lines heard before its call (and, in clip mode, earlier in it)."""
        recent = [t for secs, t in c.get("context") or [] if secs <= args.context_window]
        if same_call:
            recent += [t for t in (c.get("call_drafts") or [])[:c["tx"]] if t]
        return prompts.build(c["tgid"], recent=recent)
    model = load_model(args.model, args.compute_type, args.threads, args.device)
    args.ran_on = "GPU" if model.model.device == "cuda" else "CPU"
    audio, hyps, t0 = CallAudio(d), {}, time.time()
    if args.mode == "clip":  # each transmission on its own
        for k, c in enumerate(clips, 1):
            segs = transcribe(model, audio.clip(c), prompt_for(c, same_call=True), args.beam_size, **overrides)
            hyps[c["id"]] = clean_text(" ".join(s.text.strip() for s in segs).strip())
            progress(f"{k}/{len(clips)} clips")
    else:  # whole call, split back into transmissions by word timestamps, as the transcriber does
        by_call = collections.OrderedDict()
        for c in clips:
            by_call.setdefault(c["call"], []).append(c)
        for k, (call_path, cs) in enumerate(by_call.items(), 1):
            call_audio = audio.call(cs[0])
            texts = [""] * cs[0]["n_tx"]
            if len(call_audio) / SR >= args.min_dur:
                segs = transcribe(model, call_audio, prompt_for(cs[0]), args.beam_size, word_timestamps=True, **overrides)
                texts = split_words(segs, transmissions(load_call(os.path.join(d, call_path))))
            for c in cs:
                hyps[c["id"]] = texts[c["tx"]]
            progress(f"{k}/{len(by_call)} calls")
    print(("\r" if sys.stderr.isatty() else "") + f"  transcribed in {time.time() - t0:.0f}s" + " " * 20, file=sys.stderr)
    return hyps


def evaluate(labels, pool, hyps):
    rows = []
    for lab in labels:
        c = pool[lab["id"]]
        ref, hyp = normalize(lab["text"]), normalize(hyps[lab["id"]])
        s, dl, ins = align(ref, hyp)
        rows.append({"id": lab["id"], "status": lab["status"], "tag": c["tag"], "error_count": c.get("error_count"),
                     "duration": round(c["end"] - c["start"], 2), "ref": lab["text"], "hyp": hyps[lab["id"]],
                     "words": len(ref), "sub": s, "del": dl, "ins": ins})
    return rows


def wer(rs):
    n = sum(r["words"] for r in rs)
    return (sum(r["sub"] + r["del"] + r["ins"] for r in rs) / n * 100) if n else None


def fmt(rs, nd=1):
    w = wer(rs)
    return f"{w:.{nd}f}%" if w is not None else "n/a (no speech)"


def current_labels(d):
    """(clips by id, labels to score, number left out as unintelligible)"""
    pool = {c["id"]: c for c in read_jsonl(os.path.join(d, "clips.jsonl"))}
    labels = [lab for lab in latest_labels(d).values() if lab["id"] in pool]
    skipped = sum(lab["status"] == "unintelligible" for lab in labels)
    return pool, [lab for lab in labels if lab["status"] != "unintelligible"], skipped


def compare(d, files):
    """Re-score saved runs against the current labels, on the clips every run covered."""
    files = files or sorted(glob.glob(os.path.join(d, "results", "*.jsonl")))
    pool, labels, _ = current_labels(d)
    runs = []
    for f in files:
        lines = read_jsonl(f)
        if lines:
            name = re.sub(r"^\d{8}-\d{6}-", "", os.path.basename(f)[:-len(".jsonl")])
            runs.append((name, lines[0].get("summary", ""), {r["id"]: r["hyp"] for r in lines[1:]}))
    if not runs:
        sys.exit("no results yet: run python -m tacn_scanner.evaluation score")
    common = [lab for lab in labels if all(lab["id"] in hyps for _, _, hyps in runs)]
    print(f"{len(common)} labelled clips scored in all {len(runs)} runs (current labels)\n")
    width = max(len(n) for n, _, _ in runs)
    print(f"{'run':<{width}}    WER    sub  del  ins  empty   <2s   2-5s    5s+")
    for name, _summary, hyps in runs:
        rows = evaluate(common, pool, hyps)
        speech = [r for r in rows if r["status"] == "ok"]
        cols = [fmt([r for r in rows if lo <= r["duration"] < hi], 0) for lo, hi in ((0, 2), (2, 5), (5, 1e9))]
        print(f"{name:<{width}}  {fmt(rows):>6}  {sum(r['sub'] for r in rows):>4} {sum(r['del'] for r in rows):>4}"
              f" {sum(r['ins'] for r in rows):>4}  {sum(not r['hyp'] for r in speech):>5}  "
              + "  ".join(f"{c:>5}" for c in cols))


def score(d, args):
    pool, labels, skipped = current_labels(d)
    if not labels:
        sys.exit("no labelled clips yet: run python -m tacn_scanner.evaluation label --add 50")
    clips = [pool[lab["id"]] for lab in labels]
    if args.drafts:
        hyps = {c["id"]: c["draft"] for c in clips}
        desc = f"live transcripts saved at sampling ({', '.join(sorted({str(c['draft_model']) for c in clips}))})"
    else:
        hyps = run_whisper(d, clips, args)
        desc = f"{args.model}, {args.ran_on}, {args.mode} mode, beam {args.beam_size}" + "".join(f", {s}" for s in args.set) \
            + (f", prompt {args.prompt[:40]!r}" if args.prompt is not None else
               f", prompts {os.path.relpath(args.prompts) if os.path.exists(args.prompts) else 'DEFAULT_PROMPT'}") \
            + (f", context {args.context} lines/{args.context_window:.0f}s" if args.context else "")

    rows = evaluate(labels, pool, hyps)

    speech = [r for r in rows if r["status"] == "ok"]
    noise = [r for r in rows if r["status"] == "noise"]
    tot = {k: sum(r[k] for r in rows) for k in ("words", "sub", "del", "ins")}
    print(f"\n{desc}")
    print(f"{len(speech)} speech clips, {len(noise)} no-speech clips"
          + (f", {skipped} unintelligible left out" if skipped else ""))
    print(f"WER {fmt(rows)}   substitutions {tot['sub']}, deletions {tot['del']}, insertions {tot['ins']}"
          f" over {tot['words']} reference words")
    print(f"  clips with nothing transcribed: {sum(not r['hyp'] for r in speech)}/{len(speech)} speech clips")
    if noise:
        print(f"  no-speech clips with output:    {sum(bool(r['hyp']) for r in noise)}/{len(noise)}")
    clean = [r for r in rows if not r["error_count"]]
    errs = [r for r in rows if r["error_count"]]
    print(f"  by decode errors: none {fmt(clean)} (n={len(clean)}), some {fmt(errs)} (n={len(errs)})")
    by_tag = collections.defaultdict(list)
    for r in rows:
        by_tag[r["tag"] or "?"].append(r)
    print("  by talkgroup:", ", ".join(f"{t} {fmt(rs, 0)} (n={len(rs)})"
                                      for t, rs in sorted(by_tag.items(), key=lambda kv: -len(kv[1]))[:8]))
    worst = sorted((r for r in rows if r["sub"] + r["del"] + r["ins"]),
                   key=lambda r: -(r["sub"] + r["del"] + r["ins"]))[:args.show]
    if worst:
        print("\nmost errors:")
        for r in worst:
            print(f"  [{r['sub'] + r['del'] + r['ins']}] {r['id']}\n      ref: {r['ref'] or '(no speech)'}"
                  f"\n      hyp: {r['hyp'] or '(empty)'}")

    os.makedirs(os.path.join(d, "results"), exist_ok=True)
    name = re.sub(r"[^\w.-]+", "_", args.name or ("drafts" if args.drafts else f"{args.model}-{args.mode}"))
    out = os.path.join(d, "results", f"{dt.datetime.now():%Y%m%d-%H%M%S}-{name}.jsonl")
    with open(out, "w") as f:
        f.write(json.dumps({"summary": desc, "wer": None if wer(rows) is None else round(wer(rows), 2), **tot}) + "\n")
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print(f"\nper-clip results: {os.path.relpath(out) if out.startswith(os.getcwd() + os.sep) else out}")
