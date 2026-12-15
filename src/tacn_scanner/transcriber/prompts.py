"""Whisper's initial prompts: the default vocabulary hint, and per-talkgroup prompts from config/prompts.json."""
import json
import os

from tacn_scanner.settings import CONFIG_DIR
from tacn_scanner.transcriber.console import log

# Vocabulary hint for Whisper (biases spelling of local names/jargon).
DEFAULT_PROMPT = (
    "Chattanooga police dispatch radio. Adam, Baker, Charlie, David, Edward, Frank. "
    "10-4, copy, en route, on scene, 10-8, 10-7, 10-23, signal, subject, suspect, "
    "Hamilton County, Brainerd, East Ridge, Red Bank, Hixson, Lookout Mountain, "
    "Highway 153, I-24, I-75, Market Street, Broad Street, MLK, Amnicola, Shallowford."
)
PROMPTS_FILE = os.path.join(CONFIG_DIR, "prompts.json")
CONTEXT_CHARS = 400  # cap on recent-line context; Whisper keeps only the last ~223 prompt tokens


class Prompts:
    """Whisper initial prompts: a per-talkgroup base prompt from config/prompts.json (re-read when it
    changes; DEFAULT_PROMPT if it's missing), optionally followed by the last few lines transcribed on
    the same talkgroup, so Whisper hears each transmission as part of the conversation."""

    def __init__(self, path=PROMPTS_FILE, context_lines=0, context_window=300.0):
        self.path, self.context_lines, self.context_window = path, context_lines, context_window
        self.mtime, self.default, self.by_tg = None, DEFAULT_PROMPT, {}
        self.recent = {}  # tgid -> [(time, text)]
        self._load()

    def _load(self):
        try:
            mtime = os.stat(self.path).st_mtime if self.path else None
        except OSError:
            mtime = None
        if mtime is None or mtime == self.mtime:
            return
        self.mtime = mtime
        try:
            with open(self.path) as f:
                cfg = json.load(f)
            by_tg = {int(tg): g["prompt"] for g in cfg.get("groups", []) for tg in g.get("tgids", [])}
        except (OSError, ValueError, KeyError, TypeError) as e:
            log(f"warning: ignoring {self.path}: {e!r}")
            return
        self.default, self.by_tg = cfg.get("default", DEFAULT_PROMPT), by_tg

    def base(self, tgid):
        self._load()
        try:
            return self.by_tg.get(int(tgid), self.default)
        except (TypeError, ValueError):
            return self.default

    def remember(self, tgid, t, text):
        if self.context_lines and tgid is not None and text:
            lines = self.recent.setdefault(tgid, [])
            lines.append((t, text))
            del lines[:-self.context_lines]

    def recent_lines(self, tgid, t):
        return [text for when, text in self.recent.get(tgid, []) if 0 <= t - when <= self.context_window]

    def build(self, tgid, t=None, recent=None):
        """Prompt for a transmission on `tgid` at time `t`; `recent` overrides the remembered lines."""
        lines = self.recent_lines(tgid, t) if recent is None else recent
        lines = lines[-self.context_lines:] if self.context_lines else []
        ctx = " ".join(lines)
        if len(ctx) > CONTEXT_CHARS:
            ctx = ctx[-CONTEXT_CHARS:].split(" ", 1)[-1]
        return f"{self.base(tgid)} {ctx}".strip()
