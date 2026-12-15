"""transcriber/text.py: assigning Whisper's words to transmissions, and cleaning text.

The test set's WER results were measured with this behaviour: these tests pin it, so a change to it shows
up here first (and then needs a test set run)."""
from types import SimpleNamespace

import pytest

from tacn_scanner.transcriber.text import clean_text, split_words, tx_words


def W(word, start, end, p=0.9):
    return SimpleNamespace(word=word, start=start, end=end, probability=p)


def seg(*words):
    return SimpleNamespace(words=list(words), text="".join(w.word for w in words))


TXS = [(0.0, 2.0, 101, 1, 0), (2.0, 1.5, 202, 1, 0), (3.5, 1.0, 101, 1, 0)]


def test_tx_words_assigns_each_word_by_its_midpoint():
    segments = [seg(W(" Adam", 0.1, 0.5), W(" copy", 1.8, 2.4, 0.4)),  # midpoint 2.1: second transmission
                seg(W(" ten", 2.5, 3.0), W("-four", 3.0, 3.9)),         # midpoint 3.45: still the second
                seg(W(" go", 3.6, 4.0))]
    assert tx_words(segments, TXS) == [[(" Adam", 0.9)], [(" copy", 0.4), (" ten", 0.9), ("-four", 0.9)],
                                          [(" go", 0.9)]]


def test_tx_words_before_the_first_start_goes_to_the_first_and_none_words_are_skipped():
    txs = [(0.5, 1.0, 1, 1, 0), (2.0, 1.0, 2, 1, 0)]
    segments = [SimpleNamespace(words=None), seg(W(" early", 0.0, 0.2), W(" late", 9.0, 9.5))]
    assert tx_words(segments, txs) == [[(" early", 0.9)], [(" late", 0.9)]]
    assert tx_words([], txs) == [[], []]


def test_split_words_joins_and_cleans_each_transmissions_text():
    segments = [seg(W(" Adam", 0.1, 0.5), W(" 10", 0.6, 0.8), W("-8,", 0.8, 1.0)),
                seg(W(" Thank", 2.1, 2.5), W(" you.", 2.5, 2.9))]
    assert split_words(segments, TXS) == ["Adam 10-8,", "", ""]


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
    assert clean_text(raw) == clean
