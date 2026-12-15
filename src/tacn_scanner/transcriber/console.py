"""Console output: log lines on stderr, and a color per talkgroup for the transcript lines on stdout."""
import datetime as dt
import os
import sys

from tacn_scanner.settings import CONFIG_DIR


def log(msg):
    sys.stderr.write(f"{dt.datetime.now():%H:%M:%S} {msg}\n")
    sys.stderr.flush()


class TalkgroupColors:
    """A fixed terminal color per talkgroup, so lines from one talkgroup are easy to follow.

    Talkgroups get colors in config/whitelist.tsv order, stepping through the palette so neighbours
    (e.g. the three CPD dispatch channels) get unrelated hues; others fall back to tgid mod palette.
    The palette is 24 xterm-256 colors that read on a dark background, so with more whitelisted
    talkgroups than that a color is shared by two, the later one from the tail of the whitelist."""

    PALETTE = (196, 202, 214, 226, 154, 46, 48, 51, 39, 33, 63, 99,
               135, 171, 201, 205, 210, 223, 229, 157, 123, 117, 147, 219)
    STEP = 7  # coprime with len(PALETTE): visits every color before repeating

    def __init__(self, whitelist=os.path.join(CONFIG_DIR, "whitelist.tsv")):
        self.order = {}
        try:
            with open(whitelist) as f:
                for line in f:
                    tok = line.split("#", 1)[0].split()
                    if tok and tok[0].isdigit() and int(tok[0]) not in self.order:
                        self.order[int(tok[0])] = len(self.order)
        except OSError:
            pass

    def code(self, tg):
        try:
            i = self.order.get(int(tg), int(tg))
        except (TypeError, ValueError):
            i = 0
        return self.PALETTE[i * self.STEP % len(self.PALETTE)]

    def paint(self, tg, header, text):
        c = self.code(tg)
        return f"\033[1;38;5;{c}m{header}\033[22m {text}\033[0m"


def use_color(mode):
    if mode == "always":
        return True
    if mode == "never" or os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
