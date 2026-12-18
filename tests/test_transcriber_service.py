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
                           prompts=None, context=0, context_window=300.0, color="never", health_file=None,
                           archive_dir=None)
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


# With a media archive: the archiver thread copies, pending_calls is the queue, the main loop reads the archive.

CALL_54 = "1027-1794174003.993_856087500.0-call_54"


@pytest.fixture
def arc(tmp_path):
    a = tmp_path / "archive"
    a.mkdir()
    return a


def archived(media, arc, db_url, **kw):
    t = Transcriber(make_args(media, db_url, archive_dir=str(arc), **kw))
    t.model = service.load_model("large-v3", device="cpu")
    return t


def queue(db_url, arc, name=CALL_45, old=False, json_edit=None, ready=True):
    """Put a call in the archive with its pending_calls row, as the archiver leaves it; returns its key."""
    from tacn_scanner.db.store import add_pending, mark_ready
    path = copy_call(arc, name, json_edit=json_edit)
    key = os.path.relpath(path, arc)
    eng = make_engine(db_url)
    add_pending(eng, key, float(name.split("-")[1].split("_")[0]), old=old)
    if ready:
        mark_ready(eng, key)
    eng.dispose()
    return key


def rows(db_url):
    from tacn_scanner.db.models import PendingCall
    eng = make_engine(db_url)
    with Session(eng) as s:
        out = {r.json_path: (r.old, r.ready) for r in s.scalars(select(PendingCall))}
    eng.dispose()
    return out


def aside(db_url):
    """The json_paths of rows some run has set aside."""
    from tacn_scanner.db.models import PendingCall
    eng = make_engine(db_url)
    with Session(eng) as s:
        out = set(s.scalars(select(PendingCall.json_path).where(PendingCall.aside_run.is_not(None))))
    eng.dispose()
    return out


def run_cli(monkeypatch, media, arc, db_url, *extra):
    monkeypatch.setattr("sys.argv", ["tacn_scanner.transcriber", "--media-dir", str(media), "--archive-dir", str(arc),
                                     "--db", db_url, "--color", "never", "--device", "cpu", "--interval", "0.05",
                                     *extra])
    cli.main()


def test_archive_dir_from_the_environment_and_empty_means_none(monkeypatch, media, db_url):
    seen = []
    monkeypatch.setattr(cli, "Transcriber", lambda a: seen.append(a.archive_dir) or SimpleNamespace(
        stop=None, run=lambda: None))
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr("sys.argv", ["x", "--media-dir", str(media)])
    for value, expected in (("/archive", "/archive"), ("", None)):
        monkeypatch.setenv("SCANNER_ARCHIVE_DIR", value)
        cli.main()
        assert seen[-1] == expected


def test_once_with_an_archive_copies_transcribes_and_exits(media, arc, db_url, whisper, monkeypatch):
    copy_call(media)
    copy_call(media, CALL_54)
    run_cli(monkeypatch, media, arc, db_url, "--once")
    keys = [c.json_path for c, _ in stored(db_url)]
    assert sorted(keys) == sorted(os.path.join(DAY, n + ".json") for n in (CALL_45, CALL_54))
    assert all(os.path.exists(os.path.join(arc, k)) for k in keys)
    assert rows(db_url) == {}


def test_call_whose_original_was_deleted_is_transcribed_after_a_restart(media, arc, db_url, whisper, monkeypatch):
    from tacn_scanner.transcriber.archive import Archiver
    path = copy_call(media)
    eng = make_engine(db_url)
    a = Archiver(str(media), str(arc), eng, set(), __import__("threading").Event(), once=True, interval=0.0)
    a.run()                                         # archived and queued by an earlier run, then pruned
    eng.dispose()
    os.unlink(path)
    os.unlink(path[:-5] + ".wav")
    run_cli(monkeypatch, media, arc, db_url, "--once")
    [(call, _)] = stored(db_url)
    assert call.json_path == os.path.join(DAY, CALL_45 + ".json") and rows(db_url) == {}


def test_new_calls_before_old_ones_and_old_ones_only_with_backfill(media, arc, db_url, whisper):
    from tacn_scanner.db.store import mark_all_old
    old = queue(db_url, arc, CALL_54, old=True)
    new = queue(db_url, arc, CALL_45)
    unready = queue(db_url, arc, "1027-1794174351.004_856087500.0-call_147", ready=False)
    t = archived(media, arc, db_url, backfill=True)
    assert t.next_archived() == new                # new first, though it started later
    t.set_aside(new, "test")
    assert t.next_archived() == old
    t.set_aside(old, "test")
    assert t.next_archived() is None               # not ready: never taken
    assert unready in rows(db_url)
    t = archived(media, arc, db_url, backfill=False)
    mark_all_old(t.db)
    assert t.next_archived() is None               # old rows wait for --backfill
    assert set(rows(db_url)) == {old, new, unready}


@pytest.mark.parametrize(("edit", "name"), [
    (lambda c: {**c, "encrypted": 1}, "encrypted"),
    (lambda c: [c], "not an object"),
    (lambda c: {**c, "talkgroup": "1027"}, "talkgroup"),
])
def test_skipped_archived_calls_lose_their_row(media, arc, db_url, whisper, edit, name):
    key = queue(db_url, arc, json_edit=edit)
    t = archived(media, arc, db_url)
    assert t.process(os.path.join(arc, key)) is True
    assert rows(db_url) == {} and whisper.calls == [] and stored(db_url) == []


def test_already_stored_call_loses_its_row(media, arc, db_url, whisper):
    key = queue(db_url, arc)
    t = archived(media, arc, db_url)
    t.done.add(key)
    assert t.process(os.path.join(arc, key)) is True
    assert rows(db_url) == {}


def test_stored_call_loses_its_row(media, arc, db_url, whisper):
    key = queue(db_url, arc)
    t = archived(media, arc, db_url)
    assert t.process(os.path.join(arc, key)) is True
    [(call, _)] = stored(db_url)
    assert call.json_path == key and call.audio_path == key[:-5] + ".wav" and rows(db_url) == {}


@pytest.mark.parametrize("damage", ["json", "wav", "truncated", "both"])
def test_missing_or_unreadable_archived_files_keep_the_row_and_dont_block(media, arc, db_url, whisper, damage, capsys):
    bad = queue(db_url, arc, CALL_54)
    good = queue(db_url, arc, CALL_45)
    p = os.path.join(arc, bad)
    if damage in ("json", "both"):
        os.unlink(p)
    if damage in ("wav", "both"):
        os.unlink(p[:-5] + ".wav")
    if damage == "truncated":
        truncate_wav(p)
    t = archived(media, arc, db_url)
    for _ in range(3):
        key = t.next_archived()
        if key:
            assert t.process(os.path.join(arc, key)) is True
    assert [c.json_path for c, _ in stored(db_url)] == [good]
    assert set(rows(db_url)) == {bad} and aside(db_url) == {bad}
    assert "leaving" in capsys.readouterr().err


def test_archive_with_every_file_gone_deletes_no_row(media, arc, db_url, whisper):
    keys = {queue(db_url, arc, n) for n in (CALL_45, CALL_54)}
    shutil.rmtree(os.path.join(arc, "tacn"))       # e.g. the NAS's disk not mounted under the share
    t = archived(media, arc, db_url)
    while (key := t.next_archived()) is not None:
        t.process(os.path.join(arc, key))
    assert set(rows(db_url)) == keys and stored(db_url) == []


def test_outage_between_json_and_wav_keeps_the_row_and_retries(media, arc, db_url, whisper, monkeypatch):
    key = queue(db_url, arc)
    wav = os.path.join(arc, key[:-5] + ".wav")
    real_stat, down = os.stat, [True]

    def stat(p, *a, **k):
        if p == wav and down[0]:
            raise OSError(112, "Host is down")
        return real_stat(p, *a, **k)
    monkeypatch.setattr(os, "stat", stat)
    t = archived(media, arc, db_url)
    with pytest.raises(OSError):
        t.process(os.path.join(arc, key))
    assert rows(db_url) == {key: (False, True)} and aside(db_url) == set()
    waits = []
    monkeypatch.setattr(service, "is_down", lambda root, e: True)
    monkeypatch.setattr(service.Outage, "wait", lambda self, e: waits.append(e) or down.__setitem__(0, False) or True)
    monkeypatch.setattr(service, "Archiver", IdleArchiver)
    t.args.once = t.args.backfill = True        # rows from before this start are old
    t.run_archived()
    assert len(waits) == 1 and [c.json_path for c, _ in stored(db_url)] == [key] and rows(db_url) == {}


class IdleArchiver:
    """Stands in for the archive thread: already finished, archives nothing."""

    def __init__(self, *a, **k):
        import threading
        self.finished, self.error, self.thread = threading.Event(), None, None
        self.finished.set()

    def start(self):
        pass

    def alive(self):
        return False


def test_a_failing_call_is_set_aside_and_once_still_exits(media, arc, db_url, whisper, monkeypatch, capsys):
    whisper.fail_on = {"cpu"}
    key = queue(db_url, arc)
    monkeypatch.setattr(service, "Archiver", IdleArchiver)
    t = archived(media, arc, db_url, once=True, backfill=True)
    t.run_archived()
    assert aside(db_url) == {key} and key in rows(db_url)
    assert "cpu failed" in capsys.readouterr().err


def test_dead_archiver_thread_ends_the_run_with_status_1(media, arc, db_url, whisper, monkeypatch):
    class Dead(IdleArchiver):
        def __init__(self, *a, **k):
            super().__init__()
            self.finished.clear()
            self.error = RuntimeError("bug")
    monkeypatch.setattr(service, "Archiver", Dead)
    t = archived(media, arc, db_url)
    with pytest.raises(SystemExit) as e:
        t.run_archived()
    assert e.value.code == 1


def test_archiver_starts_after_the_import(media, arc, db_url, whisper, monkeypatch):
    t = archived(media, arc, db_url, once=True, backfill=True)
    started = []
    monkeypatch.setattr(t, "import_old_transcripts", lambda: started.append(t.archiver))
    monkeypatch.setattr(service, "Archiver", IdleArchiver)
    t.run()
    assert started == [None] and isinstance(t.archiver, IdleArchiver)


def test_stop_during_a_copy_exits_cleanly(media, arc, db_url, whisper, monkeypatch):
    import threading

    from tacn_scanner.transcriber import archive
    copy_call(media)
    real, t = archive.copy_into, archived(media, arc, db_url)
    in_copy = threading.Event()

    def slow(*a):
        in_copy.set()
        t.stop()
        return real(*a)
    monkeypatch.setattr(archive, "copy_into", slow)
    runner = threading.Thread(target=t.run)
    runner.start()
    runner.join(20)
    assert not runner.is_alive() and in_copy.is_set()
    assert not t.archiver.alive()
    assert not [f for _, _, fs in os.walk(arc) for f in fs if f.endswith(".part")]


def test_backlog_warning_counts_ready_new_rows(media, arc, db_url, whisper, capsys):
    from tacn_scanner.db.store import add_pending, mark_ready
    key = queue(db_url, arc)
    eng = make_engine(db_url)
    for i in range(4):
        add_pending(eng, f"tacn/x{i}.json", float(i))
        mark_ready(eng, f"tacn/x{i}.json")
    eng.dispose()
    archived(media, arc, db_url).process(os.path.join(arc, key))
    assert "transcription backlog 4 calls" in capsys.readouterr().err


def test_a_call_isnt_taken_before_its_json_is_archived_with_both_threads_running(media, arc, db_url, whisper,
                                                                                 monkeypatch):
    import threading

    from tacn_scanner.transcriber import archive
    real, in_json, release = archive.copy_into, threading.Event(), threading.Event()

    def slow_json(s, d, data=None):
        if d.endswith(".json"):
            in_json.set()
            assert release.wait(10)
        return real(s, d, data)
    monkeypatch.setattr(archive, "copy_into", slow_json)
    t = Transcriber(make_args(media, db_url, archive_dir=str(arc), interval=0.05))
    runner = threading.Thread(target=t.run)
    runner.start()
    try:
        deadline = time.time() + 10
        while t.archiver is None and time.time() < deadline:
            time.sleep(0.01)
        copy_call(media)                            # a new call, found while both threads run
        assert in_json.wait(10)
        key = os.path.join(DAY, CALL_45 + ".json")
        assert rows(db_url) == {key: (False, False)}  # queued, not ready: the main loop leaves it alone
        time.sleep(0.3)
        assert stored(db_url) == []
        release.set()
        while not stored(db_url) and time.time() < deadline:
            time.sleep(0.05)
        assert [c.json_path for c, _ in stored(db_url)] == [key]
    finally:
        release.set()
        t.stop()
        runner.join(20)
    assert not runner.is_alive()


def test_the_import_still_heartbeats_with_an_archive(media, arc, db_url, whisper, monkeypatch, tmp_path):
    (tmp_path / "transcripts.jsonl").write_text("")
    monkeypatch.setattr(service, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(service, "Archiver", IdleArchiver)
    t = archived(media, arc, db_url, once=True, backfill=True, health_file=str(tmp_path / "alive"))
    beats = []

    def import_jsonl(engine, path, media_dir, progress=None):
        progress(500, 1000)                         # as after each committed batch
        return {"calls": 0, "transmissions": 0, "with_json": 0, "stopped": False}
    monkeypatch.setattr(service, "import_jsonl", import_jsonl)
    real = t.heartbeat
    monkeypatch.setattr(t, "heartbeat", lambda now: beats.append(t.archiver) or real(now))
    t.run()
    assert beats and beats[0] is None              # beating during the import, before the archiver started
    assert (tmp_path / "alive").exists() and (tmp_path / "transcripts.jsonl.imported").exists()


def test_set_aside_logging_is_capped(media, arc, db_url, whisper, capsys):
    from tacn_scanner.transcriber.archive import MAX_ERRORS, RELOG
    t = archived(media, arc, db_url)
    for i in range(MAX_ERRORS + 5):
        t.note_aside(f"call {i}", now=0.0)
    t.note_aside("later", now=RELOG)
    err = capsys.readouterr().err
    assert err.count("warning: call") == MAX_ERRORS and "5 more calls left" in err and "later" in err


def test_an_outage_wait_ends_when_the_archiver_dies(media, arc, db_url, whisper, monkeypatch):
    key = queue(db_url, arc)

    class DiesDuringOutage(IdleArchiver):
        def __init__(self, *a, **k):
            super().__init__()
            self.finished.clear()
            self.up = True

        def alive(self):
            return self.up
    monkeypatch.setattr(service, "Archiver", DiesDuringOutage)
    monkeypatch.setattr(service, "is_down", lambda root, e: True)

    def wait(self, e):
        t.archiver.up = False
        assert self.stop()                       # the wait sees the dead thread and returns
        return False
    monkeypatch.setattr(service.Outage, "wait", wait)
    t = archived(media, arc, db_url, backfill=True)
    wav, real = os.path.join(arc, key[:-5] + ".wav"), os.stat
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (_ for _ in ()).throw(OSError(112, "Host is down"))
                        if p == wav else real(p, *a, **k))
    with pytest.raises(SystemExit):
        t.run_archived()


def test_a_database_error_while_setting_aside_doesnt_end_the_run(media, arc, db_url, whisper, monkeypatch, capsys):
    t = archived(media, arc, db_url)
    monkeypatch.setattr(service, "set_aside", lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
    monkeypatch.setattr(t.stop_event, "wait", lambda s: None)
    assert t.set_aside("tacn/x.json", "test") is True
    assert "can't set tacn/x.json aside" in capsys.readouterr().err


def test_backlog_warning_leaves_out_calls_set_aside(media, arc, db_url, whisper, capsys):
    from tacn_scanner.db.store import add_pending, mark_ready
    key = queue(db_url, arc)
    t = archived(media, arc, db_url)
    eng = make_engine(db_url)
    for i in range(4):
        add_pending(eng, f"tacn/x{i}.json", float(i))
        mark_ready(eng, f"tacn/x{i}.json")
    eng.dispose()
    for i in range(2):
        t.set_aside(f"tacn/x{i}.json", "test")
    t.process(os.path.join(arc, key))
    assert "transcription backlog" not in capsys.readouterr().err   # 2 left, not 4


def test_set_aside_count_is_reported_at_the_end(media, arc, db_url, whisper, monkeypatch, capsys):
    from tacn_scanner.transcriber.archive import MAX_ERRORS
    monkeypatch.setattr(service, "Archiver", IdleArchiver)
    t = archived(media, arc, db_url, once=True, backfill=True)
    for i in range(MAX_ERRORS + 2):
        t.note_aside(f"call {i}")
    t.run_archived()
    assert "2 more calls left for the next start" in capsys.readouterr().err
