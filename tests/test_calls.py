"""calls.py: a call JSON's times, and its split into transmissions.

The split is what the test set's WER results were measured with: these tests pin the current behaviour,
so a change to it shows up here first (and then needs a test set run)."""
import pytest

from tacn_scanner.calls import call_start_time, call_stop_time, name_start_time, transmissions, wav_of


@pytest.mark.parametrize(("call", "start", "stop"), [
    ({"start_time": 100, "start_time_ms": 100250, "stop_time": 105, "stop_time_ms": 105500}, 100.25, 105.5),
    ({"start_time": 100, "stop_time": 105}, 100.0, 105.0),
    ({"start_time": 100, "stop_time_ms": 0, "stop_time": 0}, 100.0, None),
    ({}, 0.0, None),
    ({"start_time": 100, "stop_time": None}, 100.0, None),
])
def test_call_times(call, start, stop):
    assert call_start_time(call) == start
    assert call_stop_time(call) == stop


def freq(pos, length, freq=851000000, errs=0):
    return {"pos": pos, "len": length, "freq": freq, "error_count": errs}


def src(pos, rid):
    return {"pos": pos, "src": rid}


def test_transmissions_one_per_freq_entry_with_the_radio_at_its_start():
    call = {"freq": 851000000,
            "freqList": [freq(0.0, 2.0), freq(2.0, 1.5), freq(3.5, 1.0)],
            "srcList": [src(0.0, 101), src(2.0, 202), src(3.5, 101)]}
    assert transmissions(call) == [
        (0.0, 2.0, 101, 851000000, 0), (2.0, 1.5, 202, 851000000, 0), (3.5, 1.0, 101, 851000000, 0)]


def test_transmissions_sorts_by_position_and_allows_a_radio_slightly_late():
    # srcList entries up to 50 ms after a freqList entry still count for it.
    call = {"freqList": [freq(2.0, 1.0), freq(0.0, 2.0)], "srcList": [src(2.04, 202), src(0.0, 101)]}
    assert [(t[0], t[2]) for t in transmissions(call)] == [(0.0, 101), (2.0, 202)]
    late = {"freqList": [freq(0.0, 2.0), freq(2.0, 1.0, freq=852000000)], "srcList": [src(0.0, 101), src(2.06, 202)]}
    assert [t[2] for t in transmissions(late)] == [101, 101]


def test_transmissions_unknown_radio_ids_are_none_or_carry_the_last_known():
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0, freq=852000000)], "srcList": [src(0.0, 0), src(1.0, -1)]}
    assert [t[2] for t in transmissions(call)] == [None, None]
    # Back-to-back key-ups with no radio ID on one frequency count as one radio and are merged.
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0)], "srcList": []}
    assert transmissions(call) == [(0.0, 2.0, None, 851000000, 0)]
    # A src of 0 after a known one keeps the known one (rid_at takes the last non-zero src).
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0, freq=852000000)], "srcList": [src(0.0, 101), src(1.0, 0)]}
    assert [t[2] for t in transmissions(call)] == [101, 101]


def test_transmissions_merges_back_to_back_keyups_by_one_radio_on_one_frequency():
    call = {"freqList": [freq(0.0, 1.0, errs=2), freq(1.2, 0.8, errs=None), freq(2.0, 1.0, errs=3), freq(3.0, 1.0)],
            "srcList": [src(0.0, 101), src(1.2, 101), src(2.0, 101), src(3.0, 202)]}
    # Merged length runs from the first start to the last end; error counts add up (None counts as 0).
    assert transmissions(call) == [(0.0, 3.0, 101, 851000000, 5), (3.0, 1.0, 202, 851000000, 0)]


def test_transmissions_merge_keeps_none_errors_when_both_are_none():
    call = {"freqList": [freq(0.0, 1.0, errs=None), freq(1.0, 1.0, errs=None)], "srcList": [src(0.0, 101)]}
    assert transmissions(call) == [(0.0, 2.0, 101, 851000000, None)]


def test_transmissions_no_merge_across_frequencies_or_radios():
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0, freq=852000000)], "srcList": [src(0.0, 101)]}
    assert len(transmissions(call)) == 2
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0)], "srcList": [src(0.0, 101), src(1.0, 202)]}
    assert len(transmissions(call)) == 2


def test_transmissions_frequency_falls_back_to_the_calls():
    call = {"freq": 853000000, "freqList": [{"pos": 0.0, "len": 1.0}], "srcList": []}
    assert transmissions(call) == [(0.0, 1.0, None, 853000000, None)]


def test_transmissions_from_srclist_alone_have_no_length_and_are_not_merged():
    call = {"freq": 851000000, "srcList": [src(1.0, 202), src(0.0, 101), src(2.0, 202)]}
    assert transmissions(call) == [
        (0.0, None, 101, 851000000, None), (1.0, None, 202, 851000000, None), (2.0, None, 202, 851000000, None)]


def test_transmissions_with_neither_list_is_the_whole_call():
    assert transmissions({"freq": 851000000}) == [(0.0, None, None, 851000000, None)]
    assert transmissions({"freqList": [], "srcList": None}) == [(0.0, None, None, None, None)]


def test_wav_of():
    assert wav_of("a/b-call_1.json") == "a/b-call_1.wav"


@pytest.mark.parametrize(("path", "start"), [
    ("tacn/2026/12/1/1027-1794173976.881_857712500.0-call_45.json", 1794173976.881),
    ("1225-1797026244_854387500.0-call_30426.json", 1797026244.0),
    ("tacn/2026/12/1/notes.json", None),
    ("1027-1794173976.881_857712500.0-call_45.wav", None),
])
def test_name_start_time(path, start):
    assert name_start_time(path) == start
