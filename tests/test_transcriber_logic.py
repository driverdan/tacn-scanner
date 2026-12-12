"""tr_transcriber.py's pure logic: splitting a call into transmissions, assigning Whisper's words to them,
cleaning text, reading WAVs, prompts, colors and the healthcheck.

The split and the text cleaning are what the test set's WER results were measured with: these tests pin
the current behaviour, so a change to it shows up here first (and then needs a test set run)."""
import os
import time
import wave
from types import SimpleNamespace

import numpy as np
import pytest

import tr_transcriber as tt


def W(word, start, end, p=0.9):
    return SimpleNamespace(word=word, start=start, end=end, probability=p)


def seg(*words):
    return SimpleNamespace(words=list(words), text="".join(w.word for w in words))


# ---------------------------------------------------------------- transmissions()

def freq(pos, length, freq=851000000, errs=0):
    return {"pos": pos, "len": length, "freq": freq, "error_count": errs}


def src(pos, rid):
    return {"pos": pos, "src": rid}


def test_transmissions_one_per_freq_entry_with_the_radio_at_its_start():
    call = {"freq": 851000000,
            "freqList": [freq(0.0, 2.0), freq(2.0, 1.5), freq(3.5, 1.0)],
            "srcList": [src(0.0, 101), src(2.0, 202), src(3.5, 101)]}
    assert tt.transmissions(call) == [
        (0.0, 2.0, 101, 851000000, 0), (2.0, 1.5, 202, 851000000, 0), (3.5, 1.0, 101, 851000000, 0)]


def test_transmissions_sorts_by_position_and_allows_a_radio_slightly_late():
    # srcList entries up to 50 ms after a freqList entry still count for it.
    call = {"freqList": [freq(2.0, 1.0), freq(0.0, 2.0)], "srcList": [src(2.04, 202), src(0.0, 101)]}
    assert [(t[0], t[2]) for t in tt.transmissions(call)] == [(0.0, 101), (2.0, 202)]
    late = {"freqList": [freq(0.0, 2.0), freq(2.0, 1.0, freq=852000000)], "srcList": [src(0.0, 101), src(2.06, 202)]}
    assert [t[2] for t in tt.transmissions(late)] == [101, 101]


def test_transmissions_unknown_radio_ids_are_none_or_carry_the_last_known():
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0, freq=852000000)], "srcList": [src(0.0, 0), src(1.0, -1)]}
    assert [t[2] for t in tt.transmissions(call)] == [None, None]
    # Back-to-back key-ups with no radio ID on one frequency count as one radio and are merged.
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0)], "srcList": []}
    assert tt.transmissions(call) == [(0.0, 2.0, None, 851000000, 0)]
    # A src of 0 after a known one keeps the known one (rid_at takes the last non-zero src).
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0, freq=852000000)], "srcList": [src(0.0, 101), src(1.0, 0)]}
    assert [t[2] for t in tt.transmissions(call)] == [101, 101]


def test_transmissions_merges_back_to_back_keyups_by_one_radio_on_one_frequency():
    call = {"freqList": [freq(0.0, 1.0, errs=2), freq(1.2, 0.8, errs=None), freq(2.0, 1.0, errs=3), freq(3.0, 1.0)],
            "srcList": [src(0.0, 101), src(1.2, 101), src(2.0, 101), src(3.0, 202)]}
    # Merged length runs from the first start to the last end; error counts add up (None counts as 0).
    assert tt.transmissions(call) == [(0.0, 3.0, 101, 851000000, 5), (3.0, 1.0, 202, 851000000, 0)]


def test_transmissions_merge_keeps_none_errors_when_both_are_none():
    call = {"freqList": [freq(0.0, 1.0, errs=None), freq(1.0, 1.0, errs=None)], "srcList": [src(0.0, 101)]}
    assert tt.transmissions(call) == [(0.0, 2.0, 101, 851000000, None)]


def test_transmissions_no_merge_across_frequencies_or_radios():
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0, freq=852000000)], "srcList": [src(0.0, 101)]}
    assert len(tt.transmissions(call)) == 2
    call = {"freqList": [freq(0.0, 1.0), freq(1.0, 1.0)], "srcList": [src(0.0, 101), src(1.0, 202)]}
    assert len(tt.transmissions(call)) == 2


def test_transmissions_frequency_falls_back_to_the_calls():
    call = {"freq": 853000000, "freqList": [{"pos": 0.0, "len": 1.0}], "srcList": []}
    assert tt.transmissions(call) == [(0.0, 1.0, None, 853000000, None)]


def test_transmissions_from_srclist_alone_have_no_length_and_are_not_merged():
    call = {"freq": 851000000, "srcList": [src(1.0, 202), src(0.0, 101), src(2.0, 202)]}
    assert tt.transmissions(call) == [
        (0.0, None, 101, 851000000, None), (1.0, None, 202, 851000000, None), (2.0, None, 202, 851000000, None)]


def test_transmissions_with_neither_list_is_the_whole_call():
    assert tt.transmissions({"freq": 851000000}) == [(0.0, None, None, 851000000, None)]
    assert tt.transmissions({"freqList": [], "srcList": None}) == [(0.0, None, None, None, None)]


# ---------------------------------------------------------------- tx_words(), split_words()

TXS = [(0.0, 2.0, 101, 1, 0), (2.0, 1.5, 202, 1, 0), (3.5, 1.0, 101, 1, 0)]


def test_tx_words_assigns_each_word_by_its_midpoint():
    segments = [seg(W(" Adam", 0.1, 0.5), W(" copy", 1.8, 2.4, 0.4)),  # midpoint 2.1: second transmission
                seg(W(" ten", 2.5, 3.0), W("-four", 3.0, 3.9)),         # midpoint 3.45: still the second
                seg(W(" go", 3.6, 4.0))]
    assert tt.tx_words(segments, TXS) == [[(" Adam", 0.9)], [(" copy", 0.4), (" ten", 0.9), ("-four", 0.9)],
                                          [(" go", 0.9)]]


def test_tx_words_before_the_first_start_goes_to_the_first_and_none_words_are_skipped():
    txs = [(0.5, 1.0, 1, 1, 0), (2.0, 1.0, 2, 1, 0)]
    segments = [SimpleNamespace(words=None), seg(W(" early", 0.0, 0.2), W(" late", 9.0, 9.5))]
    assert tt.tx_words(segments, txs) == [[(" early", 0.9)], [(" late", 0.9)]]
    assert tt.tx_words([], txs) == [[], []]


def test_split_words_joins_and_cleans_each_transmissions_text():
    segments = [seg(W(" Adam", 0.1, 0.5), W(" 10", 0.6, 0.8), W("-8,", 0.8, 1.0)),
                seg(W(" Thank", 2.1, 2.5), W(" you.", 2.5, 2.9))]
    assert tt.split_words(segments, TXS) == ["Adam 10-8,", "", ""]


# ---------------------------------------------------------------- clean_text()

@pytest.mark.parametrize(("raw", "clean"), [
    ("10-8, 10-8, 10-8, 10-8, 10-8.", "10-8."),
    ("copy copy copy copy", "copy"),
    ("copy copy copy", "copy copy copy"),             # three times isn't a loop yet
    ("Unit 5, go ahead. Unit 5, go ahead. Unit 5, go ahead. Unit 5, go ahead.", "Unit 5, go ahead."),
    ("10-4 10-4 10-4 10-4 copy", "10-4 copy"),
    ("a a a a a", "a a a a a"),                       # one-character units aren't collapsed
    (" Thank you. ", ""),
    ("You", ""),
    ("Okay.", ""),
    ("okay", "okay"),                                 # only "okay." is on the list
    ("Thanks for watching!", ""),
    ("Bye. Bye. Bye. Bye.", ""),                      # collapsed to "Bye.", then dropped
    (".", ""),
    ("...", "..."),
    ("  Engine 5 en route.  ", "Engine 5 en route."),
])
def test_clean_text(raw, clean):
    assert tt.clean_text(raw) == clean


# ---------------------------------------------------------------- read_wav()

def write_wav(path, samples, rate=16000, channels=1, width=2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(np.asarray(samples, dtype=np.int16 if width == 2 else np.uint8).tobytes())


def test_read_wav_mono_16k_is_scaled_to_plus_minus_one(tmp_path):
    write_wav(tmp_path / "a.wav", [0, 16384, -32768, 32767])
    audio = tt.read_wav(str(tmp_path / "a.wav"))
    assert audio.dtype == np.float32
    np.testing.assert_allclose(audio, [0, 0.5, -1, 32767 / 32768])


def test_read_wav_stereo_is_averaged(tmp_path):
    write_wav(tmp_path / "s.wav", [1000, 3000, -2000, 0], channels=2)  # frames (1000, 3000), (-2000, 0)
    np.testing.assert_allclose(tt.read_wav(str(tmp_path / "s.wav")), np.array([2000, -1000]) / 32768)


@pytest.mark.parametrize("rate", [8000, 44100])
def test_read_wav_resamples_to_16k(tmp_path, rate):
    t = np.arange(rate) / rate  # one second of a 440 Hz tone
    write_wav(tmp_path / "r.wav", (np.sin(2 * np.pi * 440 * t) * 10000).astype(np.int16), rate=rate)
    audio = tt.read_wav(str(tmp_path / "r.wav"))
    assert audio.dtype == np.float32
    assert len(audio) == 16000
    assert 0.25 < np.abs(audio[2000:14000]).max() < 0.35  # the tone survives at its level


def test_read_wav_refuses_8_bit(tmp_path):
    write_wav(tmp_path / "b.wav", [128, 129], width=1)
    with pytest.raises(ValueError, match="8-bit"):
        tt.read_wav(str(tmp_path / "b.wav"))


def test_read_wav_truncated_header_raises_what_process_retries_on(tmp_path):
    write_wav(tmp_path / "t.wav", [0] * 100)
    data = (tmp_path / "t.wav").read_bytes()
    (tmp_path / "t.wav").write_bytes(data[:20])
    with pytest.raises((EOFError, wave.Error)):
        tt.read_wav(str(tmp_path / "t.wav"))


# ---------------------------------------------------------------- Prompts

def test_prompts_default_without_a_file(tmp_path):
    p = tt.Prompts(str(tmp_path / "missing.json"))
    assert p.build(1027) == tt.DEFAULT_PROMPT
    assert tt.Prompts(None).build("not a number") == tt.DEFAULT_PROMPT


def test_prompts_per_talkgroup_and_reloaded_when_the_file_changes(tmp_path):
    path = tmp_path / "prompts.json"
    path.write_text('{"default": "D", "groups": [{"name": "fire", "tgids": [1061, "1241"], "prompt": "F"}]}')
    p = tt.Prompts(str(path))
    assert (p.build(1061), p.build(1241), p.build(1027), p.build(None)) == ("F", "F", "D", "D")
    path.write_text('{"groups": [{"tgids": [1027], "prompt": "L"}]}')
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert (p.build(1027), p.build(1061)) == ("L", tt.DEFAULT_PROMPT)


def test_prompts_bad_file_keeps_what_it_had(tmp_path, capsys):
    path = tmp_path / "prompts.json"
    path.write_text('{"default": "D", "groups": []}')
    p = tt.Prompts(str(path))
    path.write_text('{"groups": [{"tgids": [1]}]}')  # no "prompt"
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert p.build(1) == "D"
    assert "ignoring" in capsys.readouterr().err


def test_prompts_context_lines(tmp_path):
    p = tt.Prompts(None, context_lines=2, context_window=60)
    p.default = "BASE"
    for i, text in enumerate(["one", "", "two", "three"]):
        p.remember(1027, 100.0 + i, text)
    p.remember(1029, 100.0, "other talkgroup")
    assert p.build(1027, 104.0) == "BASE two three"
    assert p.build(1027, 200.0) == "BASE"          # older than the window
    assert p.build(1027, 50.0) == "BASE"           # lines from after t don't count
    assert p.build(1027, recent=["a", "b", "c"]) == "BASE b c"
    assert tt.Prompts(None).build(1027, recent=["x"]) == tt.DEFAULT_PROMPT  # no context lines configured


def test_prompts_context_is_capped_at_a_word_boundary():
    p = tt.Prompts(None, context_lines=1)
    p.default = "BASE"
    prompt = p.build(1, recent=["word " * 200])
    ctx = prompt[len("BASE "):]
    assert len(ctx) <= tt.CONTEXT_CHARS and ctx.startswith("word")


# ---------------------------------------------------------------- TalkgroupColors

def test_talkgroup_colors_follow_whitelist_order(tmp_path):
    wl = tmp_path / "whitelist.tsv"
    wl.write_text("# comment\n1027\n1029  # Baker\n\n1027\nabc\n1051\tnote\n")
    c = tt.TalkgroupColors(str(wl))
    assert c.order == {1027: 0, 1029: 1, 1051: 2}
    P, S = tt.TalkgroupColors.PALETTE, tt.TalkgroupColors.STEP
    assert [c.code(1027), c.code("1029"), c.code(1051)] == [P[0], P[S], P[2 * S % len(P)]]
    assert c.code(5) == P[5 * S % len(P)]            # not in the whitelist: by tgid
    assert c.code(None) == c.code("x") == P[0]
    assert c.paint(1027, "[h]", "text") == f"\033[1;38;5;{P[0]}m[h]\033[22m text\033[0m"


def test_talkgroup_colors_every_palette_color_before_repeating(tmp_path):
    wl = tmp_path / "whitelist.tsv"
    wl.write_text("\n".join(str(1000 + i) for i in range(24)))
    c = tt.TalkgroupColors(str(wl))
    assert len({c.code(1000 + i) for i in range(24)}) == 24
    assert tt.TalkgroupColors(str(tmp_path / "missing")).order == {}


# ---------------------------------------------------------------- healthcheck, wav_settled

def test_healthcheck(tmp_path):
    f = tmp_path / "alive"
    assert tt.healthcheck(str(f)) == 1
    assert tt.healthcheck(None) == 1
    f.touch()
    assert tt.healthcheck(str(f)) == 0
    old = time.time() - tt.HEALTH_MAX_AGE - 5
    os.utime(f, (old, old))
    assert tt.healthcheck(str(f)) == 1


def test_healthcheck_command_line(tmp_path, monkeypatch):
    f = tmp_path / "alive"
    f.touch()
    monkeypatch.setattr("sys.argv", ["tr_transcriber.py", "--healthcheck", "--health-file", str(f)])
    with pytest.raises(SystemExit) as e:
        tt.main()
    assert e.value.code == 0


def test_wav_settled(tmp_path):
    js = tmp_path / "c.json"
    assert not tt.wav_settled(str(js))
    (tmp_path / "c.wav").touch()
    assert not tt.wav_settled(str(js))
    old = time.time() - 3
    os.utime(tmp_path / "c.wav", (old, old))
    assert tt.wav_settled(str(js))
    assert tt.wav_of("a/b-call_1.json") == "a/b-call_1.wav"
