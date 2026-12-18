"""trunk-recorder's call JSONs: loading one, its times, its audio file, and its split into transmissions.

Standard library only: the API image, which has no numpy, imports this through db/import_jsonl.py."""
import json
import re
import time

# trunk-recorder's call file names: <tgid>-<start epoch>_<freq>-call_<n>.json
CALL_NAME = re.compile(r"(\d+)-(\d+(?:\.\d+)?)_(\d+(?:\.\d+)?)-call_\d+\.json$")


def wav_of(json_path):
    return json_path[:-len(".json")] + ".wav"


def name_start_time(path):
    """The call's start (epoch seconds) from its JSON's file name; None if the name isn't trunk-recorder's."""
    m = CALL_NAME.search(path)
    return float(m.group(2)) if m else None


def load_call(path, tries=3):
    """Parse a call JSON, allowing for one caught mid-write."""
    for i in range(tries):
        try:
            with open(path) as f:
                return json.load(f)
        except json.JSONDecodeError:
            if i == tries - 1:
                raise
            time.sleep(1)


def call_start_time(call):
    """A trunk-recorder call JSON's start, epoch seconds: start_time_ms if it has one, else start_time."""
    return call.get("start_time_ms", call.get("start_time", 0) * 1000) / 1000


def call_stop_time(call):
    """A call JSON's stop, epoch seconds, like call_start_time(); None if it has neither (or only zeros)."""
    return (call.get("stop_time_ms") or (call.get("stop_time") or 0) * 1000) / 1000 or None


def transmissions(call):
    """[(start_s, len_s, rid, freq, error_count)] per transmission; back-to-back ones by one radio merged."""
    txs = _transmissions(call)
    merged = [txs[0]]
    for t in txs[1:]:
        p = merged[-1]
        if t[2] == p[2] and t[3] == p[3] and p[1] is not None and t[1] is not None:
            errs = None if p[4] is None and t[4] is None else (p[4] or 0) + (t[4] or 0)
            merged[-1] = (p[0], t[0] + t[1] - p[0], p[2], p[3], errs)
        else:
            merged.append(t)
    return merged


def _transmissions(call):
    srcs = sorted(call.get("srcList") or [], key=lambda s: s.get("pos", 0))

    def rid_at(pos):
        rid = None
        for s in srcs:
            if s.get("pos", 0) <= pos + 0.05:
                rid = s.get("src") or rid
        return rid if rid and rid > 0 else None

    freqs = sorted(call.get("freqList") or [], key=lambda f: f.get("pos", 0))
    if freqs:
        return [(f.get("pos", 0.0), f.get("len"), rid_at(f.get("pos", 0.0)), f.get("freq") or call.get("freq"),
                 f.get("error_count")) for f in freqs]
    if srcs:
        return [(s.get("pos", 0.0), None, rid_at(s.get("pos", 0.0)), call.get("freq"), None) for s in srcs]
    return [(0.0, None, None, call.get("freq"), None)]
