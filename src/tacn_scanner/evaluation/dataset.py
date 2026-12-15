"""The test set's files: clips, labels and calls, and sampling new clips from the transcript database."""
import collections
import datetime as dt
import json
import os
import random
import shutil
import wave

import numpy as np

from tacn_scanner.calls import call_start_time, load_call, transmissions, wav_of
from tacn_scanner.db.engine import make_engine
from tacn_scanner.db.store import transcript_records
from tacn_scanner.transcriber.audio import read_wav

SR = 16000


def read_jsonl(path):
    out = []
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def append_jsonl(path, rec):
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")


def latest_labels(d):
    return {r["id"]: r for r in read_jsonl(os.path.join(d, "labels.jsonl"))}


def write_wav(path, audio):
    pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


class CallAudio:
    """16 kHz call audio from testset/calls/, cached (labelled clips often share a call)."""

    def __init__(self, d):
        self.d, self.cache = d, {}

    def call(self, clip):
        path = os.path.join(self.d, clip["wav"])
        if path not in self.cache:
            self.cache = {path: read_wav(path)}  # one call at a time is enough
        return self.cache[path]

    def clip(self, clip):
        return self.call(clip)[int(clip["start"] * SR):int(clip["end"] * SR)]


# ---------------------------------------------------------------- sampling

CONTEXT_KEEP, CONTEXT_MAX_AGE = 5, 600  # lines of earlier same-talkgroup traffic stored per clip, and their max age


def context_index(records):
    """{tgid: [(datetime, call, text)]} of live transcript lines, oldest first."""
    idx = collections.defaultdict(list)
    for r in records:
        if r.get("text") and r.get("time"):
            idx[r.get("tgid")].append((dt.datetime.fromisoformat(r["time"]), r.get("call"), r["text"]))
    for lines in idx.values():
        lines.sort(key=lambda x: x[0])
    return idx


def call_context(idx, tgid, start, call_key):
    """[[seconds before the call, text]] for the last few live lines on tgid before a call started."""
    out = [[round((start - t).total_seconds(), 1), text] for t, key, text in idx.get(tgid, [])
           if key != call_key and 0 <= (start - t).total_seconds() <= CONTEXT_MAX_AGE]
    return out[-CONTEXT_KEEP:]


def call_start(call):
    return dt.datetime.fromtimestamp(call_start_time(call))


def sample(d, tr_dir, n, min_dur, seed, db=None):
    """Add up to n random, not-yet-sampled transmissions from the transcript database to clips.jsonl."""
    clips_path = os.path.join(d, "clips.jsonl")
    have = {c["id"] for c in read_jsonl(clips_path)}
    by_call = collections.OrderedDict()
    records = list(transcript_records(make_engine(db)))
    for r in records:
        if r.get("call"):
            by_call.setdefault(r["call"], []).append(r)
    ctx_idx = context_index(records)
    cands = [(key, i) for key, recs in by_call.items() for i, r in enumerate(recs)
             if f"{os.path.basename(key)[:-5]}#{i}" not in have and (r.get("duration") or 0) >= min_dur]
    random.Random(seed).shuffle(cands)

    os.makedirs(os.path.join(d, "calls"), exist_ok=True)
    added = 0
    for key, i in cands:
        if added >= n:
            break
        src_json = os.path.join(tr_dir, "media", key)
        src_wav = wav_of(src_json)
        if not (os.path.exists(src_json) and os.path.exists(src_wav)):
            continue
        try:
            call = load_call(src_json)
            with wave.open(src_wav) as w:
                call_dur = w.getnframes() / w.getframerate()
        except (OSError, ValueError, EOFError, wave.Error):
            continue
        txs, recs = transmissions(call), by_call[key]
        if len(txs) != len(recs):  # transcribed by an older split; indexes wouldn't line up
            continue
        pos, length, rid, freq, errs = txs[i]
        if length is None:
            length = (txs[i + 1][0] if i + 1 < len(txs) else call_dur) - pos
        end = min(call_dur, pos + length)
        if end - pos < min_dur:
            continue
        base = os.path.basename(key)[:-5]
        for src, ext in ((src_json, ".json"), (src_wav, ".wav")):
            dst = os.path.join(d, "calls", base + ext)
            if not os.path.exists(dst):
                shutil.copy2(src, dst)
        r = recs[i]
        append_jsonl(clips_path, {
            "id": f"{base}#{i}", "call": f"calls/{base}.json", "wav": f"calls/{base}.wav", "tx": i,
            "n_tx": len(txs), "start": round(pos, 3), "end": round(end, 3), "time": r.get("time"),
            "tgid": call.get("talkgroup"), "tag": call.get("talkgroup_tag") or r.get("tag") or "",
            "rid": rid, "freq": freq, "error_count": errs,
            "draft": r.get("text") or "", "draft_model": r.get("model"), "source": key,
            "context": call_context(ctx_idx, call.get("talkgroup"), call_start(call), key),
            "call_drafts": [x.get("text") or "" for x in recs],
        })
        added += 1
    print(f"added {added} clips ({len(have) + added} in the set)"
          + (f"; only {added} eligible transmissions left" if added < n else ""))
