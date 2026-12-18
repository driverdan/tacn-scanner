"""transcriber/archive.py: copying calls into the media archive and queueing them in pending_calls.

Real calls from the test set, in scratch source and archive directories; the clock is injected, and
outages and failures are made by patching the module's copy and probe functions."""
import errno
import hashlib
import json
import os
import shutil
import threading

import pytest
from conftest import CALL_45, TESTSET_CALLS, add_call
from sqlalchemy import select
from sqlalchemy.orm import Session

from tacn_scanner.db.models import PendingCall
from tacn_scanner.transcriber import archive
from tacn_scanner.transcriber.archive import ArchiveDown, Archiver, Outage, StillWriting, copy_into, wav_complete

DAY = os.path.join("tacn", "2026", "11", "8")
REL = os.path.join(DAY, CALL_45 + ".json")
OTHER = "1027-1794174351.004_856087500.0-call_147"   # a later test set call


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def put(root, name=CALL_45, wav=True, json_bytes=None, truncate=None, day=DAY):
    """A test set call in root/<day>/; returns its JSON's path."""
    d = os.path.join(root, day)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, name + ".json")
    if json_bytes is None:
        shutil.copy(os.path.join(TESTSET_CALLS, name + ".json"), dst)
    else:
        with open(dst, "wb") as f:
            f.write(json_bytes)
    if wav:
        shutil.copy(os.path.join(TESTSET_CALLS, name + ".wav"), dst[:-5] + ".wav")
        if truncate:
            with open(dst[:-5] + ".wav", "r+b") as f:
                f.truncate(truncate)
    return dst


def digest(root):
    out = {}
    for d, _, files in os.walk(root):
        for f in files:
            with open(os.path.join(d, f), "rb") as fh:
                out[os.path.relpath(os.path.join(d, f), root)] = hashlib.sha256(fh.read()).hexdigest()
    return out


def rows(engine):
    with Session(engine) as s:
        return {r.json_path: (r.old, r.ready) for r in s.scalars(select(PendingCall))}


@pytest.fixture
def dirs(tmp_path):
    src, arc = tmp_path / "media", tmp_path / "archive"
    src.mkdir()
    arc.mkdir()
    return str(src), str(arc)


@pytest.fixture
def make(dirs, engine):
    made = []

    def make(done=None, once=False, clock=None):
        a = Archiver(dirs[0], dirs[1], engine, set() if done is None else done, threading.Event(), once=once,
                     interval=0.0, clock=clock or Clock())
        made.append(a)
        return a
    yield make
    for a in made:
        a.stop.set()


def run_steps(a, n=50):
    for _ in range(n):
        if not a.step():
            break


@pytest.fixture
def logs(monkeypatch):
    lines = []
    monkeypatch.setattr(archive, "log", lines.append)
    return lines


# Files.

def test_wav_complete(tmp_path):
    wav = os.path.join(TESTSET_CALLS, CALL_45 + ".wav")
    assert wav_complete(wav)
    cut = tmp_path / "cut.wav"
    shutil.copy(wav, cut)
    with open(cut, "r+b") as f:
        f.truncate(os.path.getsize(wav) - 100)
    assert not wav_complete(str(cut))
    assert not wav_complete(str(tmp_path / "missing.wav"))
    (tmp_path / "short.wav").write_bytes(b"RIFF")
    assert not wav_complete(str(tmp_path / "short.wav"))


def test_copy_into_renames_into_place_and_keeps_the_mtime(tmp_path):
    src = tmp_path / "a.wav"
    src.write_bytes(b"x" * 5000)
    os.utime(src, (1_700_000_000, 1_700_000_000))
    dst = tmp_path / "out" / "a.wav"
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / ".a.wav.part").write_bytes(b"left over by a kill")
    copy_into(str(src), str(dst))
    assert dst.read_bytes() == b"x" * 5000
    assert os.path.getmtime(dst) == 1_700_000_000
    assert os.listdir(tmp_path / "out") == ["a.wav"]   # the leftover .part was overwritten and renamed


def test_copy_into_refuses_a_source_that_changes_meanwhile(tmp_path, monkeypatch):
    src = tmp_path / "a.wav"
    src.write_bytes(b"x" * 5000)
    real = shutil.copyfileobj

    def growing(f, out, n):
        real(f, out, n)
        with open(src, "ab") as g:
            g.write(b"more")
    monkeypatch.setattr(shutil, "copyfileobj", growing)
    with pytest.raises(StillWriting):
        copy_into(str(src), str(tmp_path / "b.wav"))
    assert sorted(os.listdir(tmp_path)) == ["a.wav"]


# One call.

def test_new_call_is_archived_and_queued_ready(dirs, make, engine):
    src, arc = dirs
    put(src)
    before = digest(src)
    a = make()
    a.scan()                     # the first scan: nothing there yet is new, so start empty
    assert a.archive_call(os.path.join(src, REL), REL, old=False) == ("done", None)
    assert digest(arc) == before                       # the same files at the same relative paths
    assert digest(src) == before                       # the source is only read
    assert rows(engine) == {REL: (False, True)}


@pytest.mark.parametrize("fail_at", [1, 2])
def test_a_failure_at_any_step_leaves_no_archived_json_or_no_ready_row(dirs, make, engine, monkeypatch, fail_at):
    src, arc = dirs
    put(src)
    real, n = copy_into, []

    def failing(*args):
        n.append(1)
        if len(n) == fail_at:
            raise PermissionError("boom")
        return real(*args)
    monkeypatch.setattr(archive, "copy_into", failing)
    a = make()
    with pytest.raises(PermissionError):
        a.archive_call(os.path.join(src, REL), REL, old=False)
    assert not os.path.exists(os.path.join(arc, REL))
    assert rows(engine) in ({}, {REL: (False, False)})  # never ready
    monkeypatch.setattr(archive, "copy_into", real)
    assert a.archive_call(os.path.join(src, REL), REL, old=False) == ("done", None)   # the retry finishes it
    assert rows(engine) == {REL: (False, True)}


def test_a_kill_before_ready_is_finished_at_the_next_start(dirs, make, engine):
    src, arc = dirs
    put(src)
    put(arc)                                              # both files there, the row never marked ready
    from tacn_scanner.db.store import add_pending
    add_pending(engine, REL, 1.0, old=True)
    a = make()
    run_steps(a)
    assert rows(engine) == {REL: (True, True)}


def test_already_archived_untracked_call_is_queued_without_copying(dirs, make, engine, monkeypatch):
    src, arc = dirs
    put(src)
    put(arc)
    monkeypatch.setattr(archive, "copy_into", lambda *a: pytest.fail("copied again"))
    run_steps(make())
    assert rows(engine) == {REL: (True, True)}


def test_truncated_archived_wav_is_replaced_from_the_source(dirs, make, engine):
    src, arc = dirs
    put(src)
    put(arc, truncate=2000)
    run_steps(make())
    assert wav_complete(os.path.join(arc, REL[:-5] + ".wav"))
    assert rows(engine) == {REL: (True, True)}


def test_transcribed_call_is_archived_without_a_row(dirs, make, engine):
    src, arc = dirs
    put(src)
    run_steps(make(done={REL}))
    assert os.path.exists(os.path.join(arc, REL))
    assert rows(engine) == {}


def test_archived_and_transcribed_call_is_left_alone(dirs, make, engine, monkeypatch):
    src, arc = dirs
    put(src)
    put(arc)
    add_call(engine, 1027, 1.0, [(0.0, 1, "x")], json_path=REL)
    monkeypatch.setattr(archive, "copy_into", lambda *a: pytest.fail("copied again"))
    run_steps(make(done={REL}))
    assert rows(engine) == {}


def test_encrypted_call_is_archived_and_queued_for_the_transcriber_to_skip(dirs, make, engine):
    src, arc = dirs
    with open(os.path.join(TESTSET_CALLS, CALL_45 + ".json")) as f:
        call = json.load(f)
    put(src, json_bytes=json.dumps({**call, "encrypted": 1}).encode())
    run_steps(make())
    assert os.path.exists(os.path.join(arc, REL)) and rows(engine) == {REL: (True, True)}


@pytest.mark.parametrize("data", [b"{not json", b"[1, 2]", b'{"talkgroup": "\xff\xfe"}'])
def test_old_call_whose_json_isnt_a_call_is_not_archived(dirs, make, engine, logs, data):
    src, arc = dirs
    bad = put(src, json_bytes=data)
    os.utime(bad, (1_000_000, 1_000_000))                  # long before the newest call: not in flight
    put(src, name=OTHER, day=os.path.join("tacn", "2026", "11", "9"))
    run_steps(make())
    assert not os.path.exists(os.path.join(arc, DAY)) and REL not in rows(engine)
    assert any(m.startswith(f"warning: not archiving {REL}") for m in logs)


def test_new_call_whose_json_never_parses_is_given_up_with_that_reason(dirs, make, engine, logs):
    src, arc = dirs
    clock = Clock()
    a = make(clock=clock)
    a.scan()
    put(src, json_bytes=b'{"talkgroup": 10')
    run_steps(a)
    for _ in range(70):
        clock.t += 2
        run_steps(a)
    assert logs[-1] == f"warning: not archiving {REL}: no valid JSON after 120s"
    assert os.listdir(arc) == [] and rows(engine) == {}


def test_new_call_waits_for_its_wav_without_blocking_others(dirs, make, engine, logs):
    src, _ = dirs
    clock = Clock()
    a = make(clock=clock)
    a.scan()
    put(src, wav=False)
    put(src, name=OTHER)
    run_steps(a)
    other = os.path.join(DAY, OTHER + ".json")
    assert set(rows(engine)) == {other}                  # the other call didn't wait
    clock.t += 60
    shutil.copy(os.path.join(TESTSET_CALLS, CALL_45 + ".wav"), os.path.join(src, REL[:-5] + ".wav"))
    run_steps(a)
    assert rows(engine)[REL] == (False, True)


def test_new_call_without_a_wav_is_given_up_after_two_minutes(dirs, make, engine, logs):
    src, arc = dirs
    clock = Clock()
    a = make(clock=clock)
    a.scan()
    put(src, wav=False)
    run_steps(a)
    for _ in range(70):
        clock.t += 2
        run_steps(a)
    assert any("no complete .wav after 120s" in m for m in logs)
    assert not a.retry and rows(engine) == {} and os.listdir(arc) == []


def test_old_call_without_a_wav_is_skipped_at_once_unless_in_flight(dirs, make, engine, logs):
    src, _ = dirs
    old = put(src, truncate=1000)
    os.utime(old, (1_000_000, 1_000_000))
    newest = put(src, name=OTHER, wav=False)               # the newest JSON: in flight at startup
    a = make()
    run_steps(a)
    assert [m for m in logs if "not archiving" in m] == [f"warning: not archiving {REL}: no complete .wav"]
    assert list(a.retry) == [newest]


# The loop.

def test_new_calls_go_first_and_old_ones_newest_first(dirs, make, engine, monkeypatch):
    src, _ = dirs
    put(src, day=os.path.join("tacn", "2026", "11", "7"))
    put(src, name=OTHER)
    order = []
    real = Archiver.archive_call

    def recording(self, path, rel, old):
        order.append((os.path.basename(rel), old))
        return real(self, path, rel, old)
    monkeypatch.setattr(Archiver, "archive_call", recording)
    a = make()
    a.scan()
    put(src)                                               # found by a later scan: new
    a.step()
    run_steps(a)
    assert order == [(CALL_45 + ".json", False), (OTHER + ".json", True), (CALL_45 + ".json", True)]


def test_once_makes_one_pass_and_finishes(dirs, make, engine):
    src, _ = dirs
    put(src)
    a = make(once=True)
    a.start()
    assert a.finished.wait(10)
    assert rows(engine) == {REL: (True, True)} and a.error is None


def test_an_exception_outside_a_call_ends_the_thread(dirs, make, monkeypatch):
    a = make()
    monkeypatch.setattr(a.scanner, "scan", lambda: 1 / 0)
    monkeypatch.setattr(archive, "log", lambda m: None)
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    a.start()
    a.thread.join(10)
    assert not a.alive() and isinstance(a.error, ZeroDivisionError) and not a.finished.is_set()


# Errors and outages.

@pytest.fixture
def outages(monkeypatch):
    seen = []

    def wait(self, error):
        seen.append(str(error))
        return True
    monkeypatch.setattr(Outage, "wait", wait)
    return seen


def test_unreachable_archive_pauses_and_retries_the_call(dirs, make, engine, monkeypatch, outages):
    src, _ = dirs
    put(src)

    def down(*a):
        raise OSError(errno.EHOSTDOWN, "host is down")
    monkeypatch.setattr(archive, "copy_into", down)
    monkeypatch.setattr(archive, "probe", lambda root: (_ for _ in ()).throw(ArchiveDown("unreachable")))
    a = make()
    a.step()
    assert outages == ["[Errno 112] host is down"] and os.path.join(src, REL) in a.retry
    monkeypatch.undo()
    run_steps(a)
    assert rows(engine)[REL] == (True, True)


def test_full_archive_is_an_outage_even_though_it_answers(dirs, make, monkeypatch, outages):
    src, _ = dirs
    put(src)
    monkeypatch.setattr(archive, "copy_into", lambda *a: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    a = make()
    a.step()
    assert len(outages) == 1 and a.retry[os.path.join(src, REL)][0] == a.clock()


def test_full_archive_fails_the_probe(tmp_path, monkeypatch):
    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr("builtins.open", full)
    assert archive.is_down(str(tmp_path))


def test_one_bad_file_backs_off_while_others_are_archived(dirs, make, engine, monkeypatch, logs, outages):
    src, _ = dirs
    put(src)
    put(src, name=OTHER)
    real = copy_into

    def picky(s, d, data=None):
        if CALL_45 in s:
            raise PermissionError(errno.EACCES, "denied")
        return real(s, d, data)
    monkeypatch.setattr(archive, "copy_into", picky)
    clock = Clock()
    a = make(clock=clock)
    run_steps(a)
    assert set(rows(engine)) == {os.path.join(DAY, OTHER + ".json")} and outages == []
    assert a.retry[os.path.join(src, REL)][0] == clock.t + archive.RETRY_MIN
    clock.t += archive.RETRY_MIN
    run_steps(a)
    assert a.retry[os.path.join(src, REL)][3] == 2 * archive.RETRY_MIN       # backing off
    assert len([m for m in logs if "error: archiving" in m]) == 1             # logged once, not per retry
    monkeypatch.setattr(archive, "copy_into", real)
    clock.t += 2 * archive.RETRY_MIN
    run_steps(a)
    assert REL in rows(engine)


def test_io_error_from_the_source_backs_off(dirs, make, monkeypatch, logs, outages):
    src, _ = dirs
    put(src)
    monkeypatch.setattr(archive, "copy_into", lambda *a: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    a = make()
    a.step()
    assert outages == [] and a.retry[os.path.join(src, REL)][3] == archive.RETRY_MIN


def test_once_gives_a_failing_call_one_try(dirs, make, monkeypatch, logs):
    src, _ = dirs
    put(src)
    monkeypatch.setattr(archive, "copy_into", lambda *a: (_ for _ in ()).throw(PermissionError("denied")))
    a = make(once=True)
    run_steps(a)
    assert a.idle() and any("error: archiving" in m for m in logs)


def test_source_file_that_disappeared_is_dropped(dirs, make, engine):
    src, arc = dirs
    path = put(src)
    a = make()
    a.scan()
    os.unlink(path)
    run_steps(a)
    assert a.idle() and rows(engine) == {} and os.listdir(arc) == []


def test_outage_wait_logs_once_at_each_end_and_stops_when_asked(tmp_path, monkeypatch):
    lines, clock, ok = [], Clock(), []
    monkeypatch.setattr(archive, "log", lines.append)
    monkeypatch.setattr(archive.time, "sleep", lambda s: setattr(clock, "t", clock.t + 30))

    def flaky(root):
        if not ok:
            raise ArchiveDown("down")
    monkeypatch.setattr(archive, "probe", flaky)
    o = Outage(str(tmp_path), "archiving", lambda: clock.t > 1000 + 3600, clock)
    assert o.wait("down") is False                         # stopped after an hour of outage
    assert len(lines) == 1
    ok.append(1)
    clock.t = 1000.0
    assert o.wait("down again") is True                    # the same outage: not logged again
    assert o.wait("still full") is True                    # passes the probe, fails the copy: still the same
    assert len(lines) == 1
    o.ok()                                                 # a copy worked: the outage is over
    o.ok()
    assert len(lines) == 2 and "available again" in lines[1]


def test_probe_writes_and_removes_its_file(tmp_path):
    archive.probe(str(tmp_path))
    assert os.listdir(tmp_path) == []
    with pytest.raises(ArchiveDown):
        archive.probe(str(tmp_path / "missing"))


def test_unready_row_is_readied_at_start_even_with_the_source_pruned(dirs, make, engine):
    from tacn_scanner.db.store import add_pending
    _, arc = dirs
    put(arc)                                              # killed after the JSON's rename, before `ready`
    add_pending(engine, REL, 1.0, old=True)
    gone = os.path.join(DAY, OTHER + ".json")
    add_pending(engine, gone, 2.0, old=True)              # killed before the JSON: stays unready
    a = make(once=True)
    a.run()
    assert rows(engine) == {REL: (True, True), gone: (True, False)}


def test_source_json_pruned_between_the_copies_is_still_archived(dirs, make, engine, monkeypatch):
    src, arc = dirs
    path = put(src)
    real = copy_into

    def prune_after_wav(s, d, data=None):
        real(s, d, data)
        if d.endswith(".wav"):
            os.unlink(path)
    monkeypatch.setattr(archive, "copy_into", prune_after_wav)
    a = make()
    assert a.archive_call(path, REL, old=False) == ("done", None)
    with open(os.path.join(TESTSET_CALLS, CALL_45 + ".json"), "rb") as f, open(os.path.join(arc, REL), "rb") as g:
        assert g.read() == f.read()
    assert rows(engine) == {REL: (False, True)}


def test_copy_into_leaves_no_part_file_on_an_error(tmp_path, monkeypatch):
    src = tmp_path / "a.wav"
    src.write_bytes(b"x" * 5000)
    (tmp_path / "out").mkdir()
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    with pytest.raises(OSError):
        copy_into(str(src), str(tmp_path / "out" / "a.wav"))
    assert os.listdir(tmp_path / "out") == []


def test_per_call_errors_are_logged_at_most_max_errors_an_hour(dirs, make, monkeypatch, logs):
    src, _ = dirs
    for i in range(archive.MAX_ERRORS + 5):
        put(src, day=os.path.join("tacn", "2026", "12", str(i)))
    monkeypatch.setattr(archive, "copy_into", lambda *a: (_ for _ in ()).throw(OSError(errno.ESTALE, "stale")))
    clock = Clock()
    a = make(clock=clock)
    run_steps(a, 100)
    assert len([m for m in logs if m.startswith("error: archiving")]) == archive.MAX_ERRORS
    clock.t += archive.RELOG
    run_steps(a, 100)
    assert any("5 more calls failed to archive" in m for m in logs)


def test_a_full_disk_elsewhere_is_not_an_archive_outage(tmp_path):
    other = OSError(errno.ENOSPC, "No space left on device", "/models/x.bin")
    inside = OSError(errno.ENOSPC, "No space left on device", str(tmp_path / "tacn" / "a.wav"))
    assert not archive.is_down(str(tmp_path), other)      # the probe passes
    assert archive.is_down(str(tmp_path), inside)
    assert archive.is_down(str(tmp_path), OSError(errno.ENOSPC, "No space left on device"))
    assert archive.is_down(str(tmp_path), OSError(errno.ENOSPC, "No space left on device", 5))  # an fd


@pytest.mark.parametrize("where", ["root", "day"])
def test_first_scan_waits_for_a_fully_readable_source(dirs, make, engine, logs, monkeypatch, where):
    src, arc = dirs
    put(src)
    put(arc)
    bad = src if where == "root" else os.path.join(src, DAY)
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda d: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error"))
                        if str(d) == bad else real(d))
    a = make()
    a.step()
    a.step()
    assert a.first and len([m for m in logs if "can't read all of" in m]) == 1
    monkeypatch.setattr(os, "scandir", real)
    monkeypatch.setattr(archive, "copy_into", lambda *x: pytest.fail("an archived call copied again"))
    run_steps(a)
    assert not a.first and rows(engine) == {REL: (True, True)}   # old, recognised as archived


def test_once_with_an_unreadable_source_finishes(dirs, engine, logs):
    _, arc = dirs
    a = Archiver(os.path.join(arc, "no-such-dir"), arc, engine, set(), threading.Event(), once=True, interval=0.0)
    a.run()
    assert a.finished.is_set() and any("can't read" in m for m in logs)


def test_suppressed_error_count_is_reported_when_a_one_off_run_ends(dirs, make, logs):
    a = make(once=True)
    a.errors[:] = [a.clock(), archive.MAX_ERRORS, 4]
    a.run()
    assert any("4 more calls failed" in m for m in logs)


def test_stale_probe_files_are_removed(dirs, make, engine):
    _, arc = dirs
    stale = os.path.join(arc, archive.PROBE + "-1-2")
    open(stale, "w").close()
    make().recover()
    assert not os.path.exists(stale)


def test_copy_into_with_data_ignores_a_source_error(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.json", tmp_path / "out.json"
    src.write_bytes(b"{}")
    real = os.stat
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (_ for _ in ()).throw(OSError(errno.ESTALE, "stale"))
                        if str(p) == str(src) else real(p, *a, **k))
    copy_into(str(src), str(dst), b"{}")
    assert dst.read_bytes() == b"{}"


def test_recover_waits_out_an_outage(dirs, make, engine, monkeypatch, outages):
    from tacn_scanner.db.store import add_pending
    _, arc = dirs
    put(arc)
    add_pending(engine, REL, 1.0, old=True)
    real, fail = os.stat, [True]

    def stat(p, *x, **k):
        if p == os.path.join(arc, REL) and fail and fail.pop():
            raise OSError(errno.EHOSTDOWN, "Host is down")
        return real(p, *x, **k)
    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(archive, "is_down", lambda root, e=None: True)
    make().recover()
    assert len(outages) == 1 and rows(engine) == {REL: (True, True)}


def test_truncated_archived_wav_with_the_source_gone_is_logged(dirs, make, engine, logs):
    src, arc = dirs
    path = put(src)
    put(arc, truncate=2000)
    a = make()
    a.scan()
    os.unlink(path)
    run_steps(a)
    assert any("incomplete and the source is gone" in m for m in logs) and rows(engine) == {}


def test_suppressed_error_count_is_reported_without_another_error(dirs, make, monkeypatch, logs):
    clock = Clock()
    a = make(clock=clock)
    a.errors[:] = [clock.t, archive.MAX_ERRORS, 3]
    clock.t += archive.RELOG
    a.step()
    assert any("3 more calls failed" in m for m in logs)


def test_each_thread_probes_with_its_own_file(tmp_path, monkeypatch):
    names = []
    real = open

    def recording(p, *x, **k):
        names.append(os.path.basename(p))
        return real(p, *x, **k)
    monkeypatch.setattr("builtins.open", recording)
    archive.probe(str(tmp_path))
    t = threading.Thread(target=archive.probe, args=(str(tmp_path),))
    t.start()
    t.join()
    assert len(set(names)) == 2 and all(n.startswith(archive.PROBE) for n in names)
