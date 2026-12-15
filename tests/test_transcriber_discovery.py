"""transcriber/discovery.py. CallScanner: finds each new call JSON once, relists only directories whose mtime changed (plus one
settling listing per change), and follows new and removed directories. Its clock is injected, and
directory mtimes are set explicitly, so nothing here depends on timing or timestamp resolution."""
import os
import shutil
import time

import pytest

from tacn_scanner.transcriber.discovery import CallScanner, wav_settled


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def media(tmp_path):
    root = tmp_path / "media"
    (root / "tacn" / "2026" / "12" / "11").mkdir(parents=True)
    return root


@pytest.fixture
def scandirs(monkeypatch):
    """The directories os.scandir() was called on, in order."""
    calls = []
    real = os.scandir

    def counting(path):
        calls.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", counting)
    return calls


def touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def set_mtime(path, ns):
    os.utime(path, ns=(ns, ns))


def all_dirs(root):
    return [str(root)] + [os.path.join(d, n) for d, ns, _ in os.walk(root) for n in ns]


def test_each_new_json_is_returned_once(media, scandirs):
    day = media / "tacn" / "2026" / "12" / "11"
    a = touch(day / "1027-1-call_1.json")
    touch(day / "1027-1-call_1.wav")
    (day / "odd.json").mkdir()  # a directory named like a call isn't one
    clock = Clock()
    sc = CallScanner(str(media), settle=5, clock=clock)
    assert sc.scan() == [str(a)]
    assert sorted(scandirs) == sorted(all_dirs(media))
    assert sc.scan() == []


def test_unchanged_directories_are_not_relisted_until_settled_then_once(media, scandirs):
    touch(media / "tacn" / "2026" / "12" / "11" / "1027-1-call_1.json")
    clock = Clock()
    sc = CallScanner(str(media), settle=5, clock=clock)
    sc.scan()
    first = len(scandirs)
    clock.t += 4.9
    assert sc.scan() == []
    assert len(scandirs) == first                  # nothing changed, not settled yet: stats only
    clock.t += 0.2
    assert sc.scan() == []
    assert len(scandirs) == 2 * first              # the settling listing, once per directory
    clock.t += 100
    assert sc.scan() == []
    assert len(scandirs) == 2 * first              # and never again while nothing changes


def test_settling_listing_finds_an_entry_added_without_an_mtime_change(media, scandirs):
    day = media / "tacn" / "2026" / "12" / "11"
    touch(day / "1027-1-call_1.json")
    clock = Clock()
    sc = CallScanner(str(media), settle=5, clock=clock)
    sc.scan()
    before = os.stat(day).st_mtime_ns
    late = touch(day / "1027-2-call_2.json")       # same mtime tick as the first listing, or hidden by NFS
    set_mtime(day, before)
    clock.t += 1
    assert sc.scan() == []
    clock.t += 5
    assert sc.scan() == [str(late)]
    assert sc.scan() == []


def test_a_changed_directory_is_relisted_at_once(media, scandirs):
    day = media / "tacn" / "2026" / "12" / "11"
    sc = CallScanner(str(media), settle=5, clock=Clock())
    assert sc.scan() == []
    new = touch(day / "1027-3-call_3.json")
    set_mtime(day, os.stat(day).st_mtime_ns + 10**9)
    scandirs.clear()
    assert sc.scan() == [str(new)]
    assert scandirs == [str(day)]                  # its parents' mtimes didn't change


def test_new_and_removed_directories(media, scandirs):
    sc = CallScanner(str(media), settle=5, clock=Clock())
    sc.scan()
    new_day = media / "tacn" / "2026" / "12" / "12"
    call = touch(new_day / "1027-4-call_4.json")
    month = media / "tacn" / "2026" / "12"
    set_mtime(month, os.stat(month).st_mtime_ns + 10**9)
    assert sc.scan() == [str(call)]
    assert str(new_day) in sc.dirs

    shutil.rmtree(media / "tacn" / "2026" / "12" / "11")
    set_mtime(month, os.stat(month).st_mtime_ns + 2 * 10**9)
    assert sc.scan() == []
    assert str(media / "tacn" / "2026" / "12" / "11") not in sc.dirs
    assert str(new_day) in sc.dirs


def test_a_directory_removed_between_scans_is_forgotten(media):
    sc = CallScanner(str(media), settle=5, clock=Clock())
    sc.scan()
    shutil.rmtree(media / "tacn")  # media's own mtime changes too, but even unlisted, a failed stat is skipped
    assert sc.scan() == []
    assert set(sc.dirs) == {str(media)}


def test_missing_root(tmp_path):
    sc = CallScanner(str(tmp_path / "nope"), settle=5, clock=Clock())
    assert sc.scan() == []
    assert sc.dirs == {}


# ---------------------------------------------------------------- wav_settled()

def test_wav_settled(tmp_path):
    js = tmp_path / "c.json"
    assert not wav_settled(str(js))
    (tmp_path / "c.wav").touch()
    assert not wav_settled(str(js))
    old = time.time() - 3
    os.utime(tmp_path / "c.wav", (old, old))
    assert wav_settled(str(js))
