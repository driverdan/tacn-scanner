"""From Whisper's words to transcript lines: assigning words to transmissions, and cleaning up the text."""
import re

# Whisper hallucinates these on noise/silence.
HALLUCINATIONS = {
    "", "you", "thank you.", "thank you", "thanks for watching!", "thanks for watching.",
    "bye.", "bye", ".", "okay.", "so", "uh", "um",
}
_REPEAT = re.compile(r"(\b.{2,30}?)(?:[,.]?\s+\1){3,}", re.IGNORECASE)


def clean_text(text):
    """Collapse Whisper repetition loops ("10-8, 10-8, 10-8, ...") and drop known hallucinations."""
    text = _REPEAT.sub(r"\1", text).strip()
    return "" if text.lower() in HALLUCINATIONS else text


def tx_words(segments, txs):
    """Assign each word to the transmission it falls in (by word midpoint): [[(word, probability)]] per transmission."""
    words = [[] for _ in txs]
    starts = [t[0] for t in txs]
    for seg in segments:
        for w in seg.words or []:
            mid = (w.start + w.end) / 2
            i = max([k for k, s in enumerate(starts) if s <= mid] or [0])
            words[i].append((w.word, w.probability))
    return words


def words_text(words):
    """The transcript line for one transmission's tx_words() entry."""
    return clean_text("".join(w for w, _ in words).strip())


def split_words(segments, txs):
    """The text of each transmission."""
    return [words_text(ws) for ws in tx_words(segments, txs)]
