"""evaluation/dataset.py: sampling clips for the test set from the transcript database and trunk-recorder's calls."""
import json
import os
import shutil

import pytest
from conftest import CALL_45, TESTSET_CALLS, add_call

from tacn_scanner.evaluation.dataset import read_jsonl, sample


def test_sample_copies_calls_and_records_each_transmission_once(engine, db_url, tmp_path):
    key = f"tacn/2026/11/8/{CALL_45}.json"
    day = tmp_path / "run" / "media" / "tacn" / "2026" / "11" / "8"
    day.mkdir(parents=True)
    for ext in (".json", ".wav"):
        shutil.copy(os.path.join(TESTSET_CALLS, CALL_45 + ext), day)
    with open(day / f"{CALL_45}.json") as f:
        start = json.load(f)["start_time_ms"] / 1000
    add_call(engine, 1027, start - 60, [(0.0, 1, "earlier")])                  # its recording is gone: context only
    add_call(engine, 1027, start, [(0.0, 2010012, "Adam"), (1.98, 2020790, "copy"), (3.42, 2010012, "go")], json_path=key)
    d = tmp_path / "testset"
    d.mkdir()

    sample(str(d), str(tmp_path / "run"), 10, 0.1, seed=1, db=db_url)

    clips = {c["id"]: c for c in read_jsonl(str(d / "clips.jsonl"))}
    assert sorted(clips) == [f"{CALL_45}#{i}" for i in range(3)]
    assert {p.name for p in (d / "calls").iterdir()} == {CALL_45 + ".json", CALL_45 + ".wav"}
    c = clips[f"{CALL_45}#1"]
    assert (c["tx"], c["n_tx"], c["start"], c["rid"], c["tgid"], c["draft"], c["source"]) == (
        1, 3, 1.98, 2020790, 1027, "copy", key)
    assert c["end"] > c["start"] and c["call_drafts"] == ["Adam", "copy", "go"]
    assert [text for _, text in c["context"]] == ["earlier"]
    assert c["context"][0][0] == pytest.approx(60, abs=1)

    sample(str(d), str(tmp_path / "run"), 10, 0.1, seed=1, db=db_url)          # again: nothing left to add
    assert len(read_jsonl(str(d / "clips.jsonl"))) == 3
