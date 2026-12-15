"""Import of transcripts.jsonl, where transcripts went before there was a database."""
import datetime as dt
import json
import os
import re
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from tacn_scanner.calls import call_start_time, call_stop_time, load_call, transmissions
from tacn_scanner.db.models import Call, Talkgroup, Transmission
from tacn_scanner.db.store import done_calls
from tacn_scanner.db.talkgroups import sync_talkgroups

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
