"""testset.py's scoring: text normalization and word alignment (what every WER number rests on), and --set."""
import pytest

import testset


@pytest.mark.parametrize(("text", "words"), [
    ("10-8", ["1", "0", "8"]),
    ("ten eight", ["1", "0", "8"]),
    ("Ten-Eight.", ["1", "0", "8"]),
    ("1-0-8", ["1", "0", "8"]),
    ("twenty six", ["2", "6"]),
    ("twenty", ["2", "0"]),
    ("nineteen", ["1", "9"]),
    ("twenty ten", ["2", "0", "1", "0"]),               # tens only take a unit 1-9
    ("three hundred eight", ["3", "0", "8"]),
    ("three hundred and eight", ["3", "0", "8"]),
    ("three hundred twenty one", ["3", "2", "1"]),
    ("two hundred", ["2", "0", "0"]),
    ("fifteen hundred", ["1", "5", "hundred"]),         # only a single digit takes "hundred"
    ("six oh eight", ["6", "0", "8"]),
    ("oh my", ["oh", "my"]),                            # "oh" is a zero only next to digits
    ("unit 5 oh", ["unit", "5", "0"]),
    ("Okay, X-ray", ["ok", "x", "ray"]),
    ("xray alright enroute cellphone nought", ["x", "ray", "all", "right", "en", "route", "cell", "phone", "0"]),
    ("Copy [?] the [unintelligible] 'subject'", ["copy", "the", "subject"]),
    ("don't", ["don't"]),
    ("", []),
])
def test_normalize(text, words):
    assert testset.normalize(text) == words


@pytest.mark.parametrize(("ref", "hyp", "counts"), [
    ("a b c", "a b c", (0, 0, 0)),
    ("a b c", "a x c", (1, 0, 0)),
    ("a b c", "a c", (0, 1, 0)),
    ("a b c", "a b c d", (0, 0, 1)),
    ("a b c", "", (0, 3, 0)),
    ("", "a b", (0, 0, 2)),
    ("", "", (0, 0, 0)),
    ("a b c d", "x b c e", (2, 0, 0)),
    ("a b c d", "x b d e", (3, 0, 0)),                 # = 1 sub + 1 del + 1 ins: ties go to substitutions
])
def test_align(ref, hyp, counts):
    assert testset.align(ref.split(), hyp.split()) == counts


def test_scoring_ignores_number_formatting():
    ref, hyp = testset.normalize("Unit ten eight, en route to 2-12."), testset.normalize("unit 10-8 enroute to two twelve")
    assert testset.align(ref, hyp) == (0, 0, 0)


def test_wer():
    rows = [{"words": 4, "sub": 1, "del": 0, "ins": 1}, {"words": 6, "sub": 0, "del": 1, "ins": 0}]
    assert testset.wer(rows) == pytest.approx(30.0)
    assert testset.wer([{"words": 0, "sub": 0, "del": 0, "ins": 2}]) is None
    assert testset.fmt([]) == "n/a (no speech)"


def test_parse_sets():
    assert testset.parse_sets(["vad_filter=False", "beam_size=3", "lang=en", "x=a=b", "t=(1, 2)", "e="]) == {
        "vad_filter": False, "beam_size": 3, "lang": "en", "x": "a=b", "t": (1, 2), "e": ""}
    with pytest.raises(SystemExit, match="key=value"):
        testset.parse_sets(["vad_filter"])
