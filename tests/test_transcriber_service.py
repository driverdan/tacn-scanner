"""transcriber/service.py: Transcriber.process() and run() with Whisper faked: what gets stored for a real call from the test
set, which calls are skipped before any Whisper run, retrying a half-copied WAV, --once, and the move
from a failing GPU to the CPU."""
import argparse
import json
import os
import shutil
import time
from types import SimpleNamespace

import pytest
from conftest import CALL_45, TESTSET_CALLS
from sqlalchemy import select
from sqlalchemy.orm import Session

from tacn_scanner.db.engine import make_engine
from tacn_scanner.db.models import Call
from tacn_scanner.transcriber import cli, service
from tacn_scanner.transcriber.prompts import DEFAULT_PROMPT
from tacn_scanner.transcriber.service import PENDING_TIMEOUT, Transcriber

DAY = os.path.join("tacn", "2026", "11", "8")


def W(word, start, end, p=0.9):
    return SimpleNamespace(word=word, start=start, end=end, probability=p)


class FakeModel:
    def __init__(self, device="cpu"):
        self.model = SimpleNamespace(device=device)


class FakeWhisper:
    """Stands in for load_model() and transcribe(); records each transcription's prompt."""

    def __init__(self, segments=None, fail_on=()):
        self.segments = segments if segments is not None else []
        self.fail_on = set(fail_on)   # devices whose transcribe() raises
        self.calls = []
        self.loaded = []

    def load_model(self, name, compute_type=None, threads=None, device="auto"):
        self.loaded.append(device)
        return FakeModel("cuda" if device in ("auto", "gpu") else "cpu")

    def transcribe(self, model, audio, prompt=None, beam_size=5, word_timestamps=False, **kw):
        self.calls.append({"device": model.model.device, "prompt": prompt, "seconds": len(audio) / 16000})
        if model.model.device in self.fail_on:
            raise RuntimeError(f"{model.model.device} failed")
        return self.segments


@pytest.fixture
def whisper(monkeypatch):
    fake = FakeWhisper([SimpleNamespace(words=[W(" Adam", 0.1, 0.5), W(" 10", 0.6, 0.9, 0.3), W("-8.", 0.9, 1.2)]),
                        SimpleNamespace(words=[W(" Copy.", 2.2, 2.6)]),
                        SimpleNamespace(words=[W(" Thank", 3.5, 3.7), W(" you.", 3.7, 3.9)])])
    monkeypatch.setattr(service, "load_model", fake.load_model)
    monkeypatch.setattr(service, "transcribe", fake.transcribe)
    return fake


def make_args(media, db_url, **kw):
    a = argparse.Namespace(media_dir=str(media), db=db_url, backfill=False, once=False, interval=1.0, model="large-v3",
                           device="cpu", compute_type=None, threads=1, beam_size=5, min_dur=0.6, prompt=None,
                           prompts=None, context=0, context_window=300.0, color="never", health_file=None)
    vars(a).update(kw)
    return a


def copy_call(media, name=CALL_45, json_edit=None, wav=True):
    """Copy a test-set call into media/<DAY>/; returns its JSON's path."""
    d = os.path.join(media, DAY)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, name + ".json")
    with open(os.path.join(TESTSET_CALLS, name + ".json")) as f:
        call = json.load(f)
    if json_edit:
        call = json_edit(call)
    with open(dst, "w") as f:
        json.dump(call, f)
    if wav:
        shutil.copy(os.path.join(TESTSET_CALLS, name + ".wav"), dst[:-5] + ".wav")
    return dst


def stored(db_url):
    eng = make_engine(db_url)
    with Session(eng) as s:
        calls = s.scalars(select(Call).order_by(Call.id)).all()
        out = [(c, list(c.transmissions)) for c in calls]
    eng.dispose()
    return out


@pytest.fixture
def media(tmp_path):
    m = tmp_path / "media"
    m.mkdir()
    return m


def transcriber(media, db_url, device="cpu", **kw):
    t = Transcriber(make_args(media, db_url, device=device, **kw))
    t.model = service.load_model("large-v3", device=device)
    return t


def test_process_stores_a_real_call_split_by_radio(media, db_url, whisper):
    path = copy_call(media)
    t = transcriber(media, db_url)
    assert t.process(path) is True
    with open(path) as f:
        meta = json.load(f)
    [(call, txs)] = stored(db_url)
    assert call.json_path == os.path.join(DAY, CALL_45 + ".json")
    assert call.audio_path == os.path.join(DAY, CALL_45 + ".wav")
    assert (call.tgid, call.talkgroup_tag, call.system, call.freq) == (1027, "HC CPD A (Adam Dispatch)", "tacn", 857712500)
    assert call.start_time == pytest.approx(1794173976.881)
    assert call.stop_time == pytest.approx(1794173983.590)
    assert call.duration == pytest.approx(3.96)
    assert call.emergency is False
    assert (call.model, call.device) == ("large-v3", "cpu")
    assert call.transcribed_at is not None and call.proc_s is not None
    assert call.meta == meta
    assert call.text == "Adam 10-8. Copy."   # the third transmission's "Thank you." is a hallucination
    assert call.talkgroup.name == "HC CPD A (Adam Dispatch)"  # from talkgroups.tsv (conftest)
    assert [(x.idx, x.rid, x.offset, x.duration, x.error_count, x.text) for x in txs] == [
        (0, 2010012, 0.0, 1.98, 90, "Adam 10-8."),
        (1, 2020790, 1.98, 1.44, 0, "Copy."),
        (2, 2010012, 3.42, 0.54, 0, "")]
    assert txs[0].words == [["Adam", 0.9], ["10", 0.3], ["-8.", 0.9]]
    assert txs[2].words == []                      # no words stored for an empty transmission
    assert txs[1].start_time == pytest.approx(1794173976.881 + 1.98)
    assert all(x.tgid == 1027 and x.freq == 857712500 for x in txs)
    assert [c["prompt"] for c in whisper.calls] == [DEFAULT_PROMPT]
    assert t.process(path) is True                 # already done: not transcribed again
    assert len(whisper.calls) == 1


def test_lines_printed_for_transmissions_with_text(media, db_url, whisper, capsys):
    transcriber(media, db_url).process(copy_call(media))
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 2
    assert out[0].endswith("HC CPD A (Adam Dispatch) (1027) RID 2010012: Adam 10-8.")


def test_short_call_is_stored_empty_without_whisper(media, db_url, whisper):
    path = copy_call(media)
    t = transcriber(media, db_url, min_dur=10.0)
    assert t.process(path) is True
    [(call, txs)] = stored(db_url)
    assert call.text == "" and all(x.text == "" and x.words == [] for x in txs)
    assert whisper.calls == []


@pytest.mark.parametrize(("edit", "warning"), [
    (lambda c: {**c, "encrypted": 1}, None),
    (lambda c: [c], "not a call JSON"),
    (lambda c: {k: v for k, v in c.items() if k != "talkgroup"}, "is not a number"),
    (lambda c: {**c, "talkgroup": "1027"}, "is not a number"),
    (lambda c: {**c, "talkgroup": True}, "is not a number"),
])
def test_calls_skipped_before_whisper(media, db_url, whisper, capsys, edit, warning):
    path = copy_call(media, json_edit=edit)
    t = transcriber(media, db_url)
    assert t.process(path) is True
    assert whisper.calls == []
    assert stored(db_url) == []
    err = capsys.readouterr().err
    assert (warning in err) if warning else "warning" not in err


def test_unreadable_json_and_missing_wav_are_skipped(media, db_url, whisper, capsys, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)  # load_call() retries a half-written JSON
    path = copy_call(media, wav=False)
    t = transcriber(media, db_url)
    assert t.process(path) is True
    assert "no .wav" in capsys.readouterr().err
    with open(path, "w") as f:
        f.write('{"talkgroup": 10')
    assert t.process(path) is True
    assert "skipping" in capsys.readouterr().err
    assert whisper.calls == [] and stored(db_url) == []


def truncate_wav(path):
    wav = path[:-5] + ".wav"
    with open(wav, "rb") as f:
        head = f.read(20)
    with open(wav, "wb") as f:
        f.write(head)


def test_half_copied_wav_is_retried(media, db_url, whisper):
    path = copy_call(media)
    truncate_wav(path)
    t = transcriber(media, db_url)
    assert t.process(path) is False                # not finished with it: try again later
    assert whisper.calls == [] and stored(db_url) == []
    shutil.copy(os.path.join(TESTSET_CALLS, CALL_45 + ".wav"), path[:-5] + ".wav")
    assert t.process(path) is True
    assert len(stored(db_url)) == 1


def test_next_call_waits_for_the_wav_to_settle_and_respects_retry_at(media, db_url, whisper):
    path = copy_call(media)
    t = transcriber(media, db_url)
    now = time.time()
    t.pending[path] = now
    assert t.next_call(now) == (None, None)        # the WAV was written just now
    old = now - 10
    os.utime(path[:-5] + ".wav", (old, old))
    t.retry_at[path] = now + 2
    assert t.next_call(now) == (None, None)
    assert t.next_call(now + 2) == (path, now)
    assert path not in t.pending and path not in t.retry_at


def test_next_call_gives_up_after_pending_timeout_then_takes_the_backlog(media, db_url, whisper, capsys):
    path = copy_call(media, wav=False)
    t = transcriber(media, db_url)
    t.pending[path] = 0.0
    t.backlog = ["older", "oldest"]
    assert t.next_call(PENDING_TIMEOUT + 1) == ("oldest", None)
    assert t.pending == {}
    assert "no complete .wav" in capsys.readouterr().err


def test_once_transcribes_the_backlog_and_exits(media, db_url, whisper, monkeypatch, capsys):
    good = copy_call(media)
    second = copy_call(media, "1027-1794174003.993_856087500.0-call_54")
    copy_call(media, "1027-1794174351.004_856087500.0-call_147", json_edit=lambda c: {**c, "encrypted": 1})
    truncated = copy_call(media, "1027-1794174479.212_857937500.0-call_169")
    truncate_wav(truncated)
    os.utime(good, (1, 1))   # the backlog goes oldest first, by the JSON's mtime
    argv = ["tacn_scanner.transcriber", "--once", "--media-dir", str(media), "--db", db_url, "--color", "never",
            "--device", "cpu"]
    monkeypatch.setattr("sys.argv", argv)
    cli.main()
    calls = [c for c, _ in stored(db_url)]
    assert [c.json_path for c in calls] == [os.path.relpath(p, media) for p in (good, second)]
    err = capsys.readouterr().err
    assert "incomplete .wav" in err and "4 untranscribed calls" in err
    n = len(whisper.calls)
    cli.main()                                      # again: the stored calls are not redone
    err = capsys.readouterr().err
    assert len(whisper.calls) == n
    assert "2 untranscribed calls" in err          # the encrypted and the truncated one are looked at again


def test_without_backfill_existing_calls_are_skipped(media, db_url, whisper, monkeypatch):
    copy_call(media)
    t = Transcriber(make_args(media, db_url))
    t.stopping = True                              # run() returns after the startup scan
    t.run()
    assert t.backlog == []


def test_gpu_failure_moves_to_the_cpu_when_the_cpu_succeeds(media, db_url, whisper):
    whisper.fail_on = {"cuda"}
    path = copy_call(media)
    t = transcriber(media, db_url, device="auto")
    assert t.model.model.device == "cuda"
    assert t.process(path) is True
    assert t.model.model.device == "cpu"
    assert [c["device"] for c in whisper.calls] == ["cuda", "cpu"]
    [(call, _)] = stored(db_url)
    assert call.device == "cpu"


def test_gpu_model_kept_when_the_cpu_fails_too(media, db_url, whisper):
    whisper.fail_on = {"cuda", "cpu"}
    path = copy_call(media)
    t = transcriber(media, db_url, device="auto")
    with pytest.raises(RuntimeError, match="cpu failed"):
        t.process(path)
    assert t.model.model.device == "cuda"
    assert stored(db_url) == []


def test_gpu_only_device_doesnt_fall_back(media, db_url, whisper):
    whisper.fail_on = {"cuda"}
    t = transcriber(media, db_url, device="gpu")
    with pytest.raises(RuntimeError, match="cuda failed"):
        t.process(copy_call(media))
    assert [c["device"] for c in whisper.calls] == ["cuda"]


def test_heartbeat_writes_the_health_file_at_most_every_5s(media, db_url, whisper, tmp_path):
    health = tmp_path / "alive"
    t = transcriber(media, db_url, health_file=str(health))
    t.heartbeat(100.0)
    assert health.exists()
    health.unlink()
    t.heartbeat(104.0)
    assert not health.exists()
    t.heartbeat(105.0)
    assert health.exists()
