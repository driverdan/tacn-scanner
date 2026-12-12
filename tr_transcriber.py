#!/usr/bin/env python3
"""Whisper transcription of trunk-recorder calls.

trunk-recorder writes one audio file plus one JSON per call under its captureDir
(<media>/<system>/YYYY/M/D/<tgid>-<epoch>_<freq>-call_N.{wav,json}); the JSON appears once the
call is over. This program watches for new call JSONs, transcribes the audio with
faster-whisper, and splits the text back into the call's transmissions (freqList/srcList)
using word timestamps, so each line carries the radio ID that spoke it.

Each call goes into the database (scanner_db.py: one calls row plus one transmissions row per
transmission, with talkgroup, radio ID, timing, word probabilities and the call's audio path), and
each transmission with text is printed as one line. Calls already in the database are never redone.

Runs as the `transcriber` service in compose.yaml (see Dockerfile), or directly from the venv.
SIGTERM/SIGINT finish the call in progress and exit 0.
"""
import argparse
import datetime as dt
import json
import os
import re
import signal
import sys
import time
import wave
from math import gcd

import numpy as np
from scipy.signal import resample_poly

import scanner_db

# $SCANNER_CONFIG_DIR and $SCANNER_DATA_DIR (the image's mount points), else the repo's config/, logs/trunk-recorder/.
CONFIG_DIR, DATA_DIR = scanner_db.CONFIG_DIR, scanner_db.DATA_DIR
PENDING_TIMEOUT = 120  # seconds a new call may wait for its WAV
HEALTH_MAX_AGE = 120   # seconds without a heartbeat before --healthcheck fails (one call takes far less)

# Vocabulary hint for Whisper (biases spelling of local names/jargon).
DEFAULT_PROMPT = (
    "Chattanooga police dispatch radio. Adam, Baker, Charlie, David, Edward, Frank. "
    "10-4, copy, en route, on scene, 10-8, 10-7, 10-23, signal, subject, suspect, "
    "Hamilton County, Brainerd, East Ridge, Red Bank, Hixson, Lookout Mountain, "
    "Highway 153, I-24, I-75, Market Street, Broad Street, MLK, Amnicola, Shallowford."
)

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


def gpu_compute_types():
    """The compute types CTranslate2 can run on this machine's GPU; empty if it has no usable GPU.

    CTranslate2 calls every GPU "cuda": NVIDIA with the PyPI wheel, AMD with its ROCm wheel."""
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() < 1:
            return set()
        return set(ctranslate2.get_supported_compute_types("cuda"))
    except Exception as e:  # a GPU build without its runtime libraries, a driver that won't start, ...
        log(f"warning: GPU check failed: {e!r}")
        return set()


def whisper_model_class():
    """faster-whisper's WhisperModel with its word alignment guarded (imported here, not at the top,
    so --healthcheck and --help don't load it)."""
    from faster_whisper import WhisperModel

    class Model(WhisperModel):
        def find_alignment(self, tokenizer, text_tokens, *args, **kwargs):
            # When the speech left after VAD is a few ms over a 30 s window, the last window is a
            # frame or two long. Whisper still decodes text for it (a hallucination), its alignment
            # comes back empty, and faster-whisper 1.2.1 then raises IndexError indexing the empty
            # array. No words for that window is the right answer: tx_words() then drops its text.
            try:
                return super().find_alignment(tokenizer, text_tokens, *args, **kwargs)
            except IndexError:
                return [[] for _ in text_tokens]

    return Model


def load_model(name, compute_type=None, threads=None, device="auto"):
    """Load Whisper on the GPU or the CPU; `model.model.device` ("cuda" or "cpu") says which it is.

    device "auto" uses the GPU if there is one and Whisper actually runs on it, else the CPU.
    "gpu" fails instead of falling back. compute_type None means float16 on a GPU (float32 if it
    can't do float16) and int8 on the CPU; a given one is used on either."""
    WhisperModel = whisper_model_class()
    if device != "cpu":
        types = gpu_compute_types()
        try:
            if not types:
                raise RuntimeError("no GPU that CTranslate2 can use")
            ct = compute_type or ("float16" if "float16" in types else "float32")
            log(f"loading whisper model {name} on the GPU ({ct})...")
            model = WhisperModel(name, device="cuda", compute_type=ct)
            # A GPU can load the model and still fail on the first real work (unsupported chip,
            # not enough memory), so run a second of noise through the whole pipeline first.
            noise = np.random.default_rng(0).normal(0, 0.01, 16000).astype(np.float32)
            transcribe(model, noise, vad_filter=False, word_timestamps=True)
            log("whisper ready (GPU)")
            return model
        except Exception as e:
            if device != "auto":
                raise
            log(f"GPU not used ({e}); falling back to the CPU")
            model = None  # free whatever was loaded before loading again
    threads = threads or max(1, (os.cpu_count() or 4) // 2)
    ct = compute_type or "int8"
    log(f"loading whisper model {name} on the CPU ({ct}, {threads} threads)...")
    model = WhisperModel(name, device="cpu", compute_type=ct, cpu_threads=threads)
    log("whisper ready (CPU)")
    return model


def transcribe(model, audio16k, prompt=DEFAULT_PROMPT, beam_size=5, word_timestamps=False, **overrides):
    """Run Whisper on 16 kHz float32 audio with the settings tuned for radio traffic; returns segments.

    `overrides` replace or add faster-whisper transcribe() options (testset.py score --set uses this)."""
    opts = dict(
        language="en", beam_size=beam_size, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        initial_prompt=prompt, condition_on_previous_text=False,
        no_speech_threshold=0.6, log_prob_threshold=-1.0, word_timestamps=word_timestamps,
    )
    opts.update(overrides)
    segments, _ = model.transcribe(audio16k, **opts)
    return list(segments)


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


def wav_of(json_path):
    return json_path[:-len(".json")] + ".wav"


def wav_settled(json_path, quiet=2.0):
    """True once the call's WAV exists and hasn't been written to for `quiet` seconds."""
    try:
        return time.time() - os.stat(wav_of(json_path)).st_mtime > quiet
    except FileNotFoundError:
        return False


def read_wav(path):
    """16 kHz mono float32 audio from a PCM WAV (trunk-recorder's compressWav must be false)."""
    with wave.open(path) as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"{width * 8}-bit WAV not supported")
    audio = np.frombuffer(raw, dtype=np.int16).reshape(-1, ch).mean(axis=1).astype(np.float32) / 32768.0
    if rate != 16000:
        g = gcd(16000, rate)
        audio = resample_poly(audio, 16000 // g, rate // g).astype(np.float32)
    return audio


class CallScanner:
    """Finds new call JSONs under the media dir. A directory whose mtime hasn't changed costs one stat:
    its subdirectories are remembered (a new one changes its mtime), and its files were seen already.

    A directory is listed when its mtime changes, and once more after that mtime has been observed
    unchanged for `settle` seconds (local monotonic time, so the file server's clock doesn't matter).
    That second listing catches an entry added just after the first one in the same mtime tick, or
    hidden from it by NFS attribute caching. Until then the directory is treated as unchanged."""

    SETTLE = 5.0  # seconds; well over NFS's attribute cache time (actimeo=1)

    def __init__(self, root, settle=SETTLE, clock=time.monotonic):
        self.root, self.settle, self.clock = root, settle, clock
        self.dirs = {}  # path -> [mtime_ns, time that mtime was first seen, [subdirs], listed since it settled]
        self.seen = set()

    def scan(self):
        """The paths of call JSONs not returned by an earlier scan."""
        found, visited, now = [], set(), self.clock()
        stack = [self.root]
        while stack:
            d = stack.pop()
            try:
                mtime = os.stat(d).st_mtime_ns
            except OSError:  # removed since it was listed, or unreadable
                continue
            visited.add(d)
            state = self.dirs.get(d)
            if state is None or state[0] != mtime:
                state = self.dirs[d] = [mtime, now, None, False]
            elif state[3] or now - state[1] < self.settle:
                stack.extend(state[2])
                continue
            else:
                state[3] = True  # the settling listing
            try:
                entries = list(os.scandir(d))
            except OSError:
                del self.dirs[d]
                continue
            state[2] = [e.path for e in entries if e.is_dir()]
            stack.extend(state[2])
            for e in entries:
                if e.name.endswith(".json") and e.path not in self.seen and not e.is_dir():
                    self.seen.add(e.path)
                    found.append(e.path)
        if self.dirs.keys() - visited:  # forget removed directories
            self.dirs = {d: s for d, s in self.dirs.items() if d in visited}
        return found


def load_call(path, tries=3):
    """Parse a call JSON, allowing for one caught mid-write."""
    for i in range(tries):
        try:
            with open(path) as f:
                return json.load(f)
        except json.JSONDecodeError:
            if i == tries - 1:
                raise
            time.sleep(1)


def transmissions(call):
    """[(start_s, len_s, rid, freq, error_count)] per transmission; back-to-back ones by one radio merged."""
    txs = _transmissions(call)
    merged = [txs[0]]
    for t in txs[1:]:
        p = merged[-1]
        if t[2] == p[2] and t[3] == p[3] and p[1] is not None and t[1] is not None:
            errs = None if p[4] is None and t[4] is None else (p[4] or 0) + (t[4] or 0)
            merged[-1] = (p[0], t[0] + t[1] - p[0], p[2], p[3], errs)
        else:
            merged.append(t)
    return merged


def _transmissions(call):
    srcs = sorted(call.get("srcList") or [], key=lambda s: s.get("pos", 0))

    def rid_at(pos):
        rid = None
        for s in srcs:
            if s.get("pos", 0) <= pos + 0.05:
                rid = s.get("src") or rid
        return rid if rid and rid > 0 else None

    freqs = sorted(call.get("freqList") or [], key=lambda f: f.get("pos", 0))
    if freqs:
        return [(f.get("pos", 0.0), f.get("len"), rid_at(f.get("pos", 0.0)), f.get("freq") or call.get("freq"),
                 f.get("error_count")) for f in freqs]
    if srcs:
        return [(s.get("pos", 0.0), None, rid_at(s.get("pos", 0.0)), call.get("freq"), None) for s in srcs]
    return [(0.0, None, None, call.get("freq"), None)]


def mtime_of(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


class Transcriber:
    """Watches a trunk-recorder media dir and stores each finished call and its transmissions in the
    database. Calls already in the database are skipped."""

    def __init__(self, args):
        self.args = args
        self.db = scanner_db.make_engine(args.db)
        self.talkgroups = scanner_db.TalkgroupSync(self.db)
        self.talkgroups.check()
        self.colors = TalkgroupColors() if use_color(args.color) else None
        self.prompts = Prompts(None if args.prompt is not None else args.prompts, args.context, args.context_window)
        if args.prompt is not None:
            self.prompts.default = args.prompt
        self.scanner = CallScanner(args.media_dir)
        self.done = scanner_db.done_calls(self.db)
        # trunk-recorder writes the call JSON first, then copies the WAV in from its temp dir, so a new
        # call waits in `pending` until its WAV exists and has stopped changing.
        self.pending = {}     # call JSON -> time first seen
        self.retry_at = {}    # call JSON -> earliest time to try a half-written WAV again
        self.backlog = []     # calls from before startup, newest first (popped oldest first)
        self.model = None
        self.stopping = False
        self.last_beat = 0.0

    def rel(self, path):
        return os.path.relpath(path, self.args.media_dir)

    def stop(self, signum=None, _frame=None):
        if not self.stopping:
            log(f"{signal.Signals(signum).name if signum else 'stop'} received: finishing the current call, then exiting")
        self.stopping = True

    def heartbeat(self, now):
        """Touch the health file (at most every 5 s) so `--healthcheck` can tell the loop is alive."""
        if not self.args.health_file or now - self.last_beat < 5:
            return
        self.last_beat = now
        try:
            with open(self.args.health_file, "w"):
                pass
        except OSError as e:
            log(f"warning: can't write health file {self.args.health_file}: {e}")
            self.args.health_file = None

    def process(self, path):
        """Transcribe and store one call. True when finished with it (stored, already stored, or skipped);
        False if its WAV isn't complete yet (try again later). Raises if the call failed."""
        args, key = self.args, self.rel(path)
        if key in self.done:
            return True
        try:
            call = load_call(path)
        except (OSError, json.JSONDecodeError) as e:
            log(f"warning: skipping {key}: {e}")
            return True
        if not isinstance(call, dict):
            log(f"warning: skipping {key}: not a call JSON")
            return True
        if call.get("encrypted"):
            return True
        tg, tag = call.get("talkgroup"), call.get("talkgroup_tag") or ""
        if type(tg) is not int:  # calls.tgid can't be empty: don't spend Whisper on a call that can't be stored
            log(f"warning: skipping {key}: talkgroup {tg!r} is not a number")
            return True
        audio_path = wav_of(path)
        if not os.path.exists(audio_path):
            log(f"warning: skipping {key}: no .wav (is compressWav on?)")
            return True

        txs = transmissions(call)
        t_call = scanner_db.call_start_time(call)
        started = time.time()
        try:
            audio = read_wav(audio_path)
        except (EOFError, wave.Error):
            return False  # still being copied into place
        dur = len(audio) / 16000
        words = [[] for _ in txs]
        if dur >= args.min_dur:
            words = tx_words(self.transcribe(audio, self.prompts.build(tg, t_call)), txs)
        texts = [words_text(ws) for ws in words]
        proc = time.time() - started

        label = tag or f"TG {tg}"
        rows, shown = [], []
        for i, ((pos, length, rid, freq, errs), text, ws) in enumerate(zip(txs, texts, words, strict=True)):
            if length is None:
                nxt = txs[i + 1][0] if i + 1 < len(txs) else dur
                length = max(0.0, nxt - pos)
            self.prompts.remember(tg, t_call + pos, text)
            rows.append(scanner_db.Transmission(
                idx=i, tgid=tg, start_time=t_call + pos, offset=round(pos, 3), duration=round(length, 2),
                rid=rid, freq=freq, error_count=errs, text=text,
                words=[[w.strip(), round(p, 3)] for w, p in ws] if text else []))
            if text:
                ts = dt.datetime.fromtimestamp(t_call + pos)
                header = (f"[{ts:%H:%M:%S}] {label}" + (f" ({tg})" if tag else "")
                          + (f" RID {rid}" if rid else "") + ":")
                shown.append(self.colors.paint(tg, header, text) if self.colors else f"{header} {text}")
        stop = scanner_db.call_stop_time(call)
        # One transaction per call, so a kill mid-call can't leave half of a call behind.
        self.talkgroups.check()
        scanner_db.save_call(self.db, scanner_db.Call(
            json_path=key, audio_path=self.rel(audio_path), audio_type="wav", system=call.get("short_name"),
            tgid=tg, talkgroup_tag=tag, start_time=t_call, stop_time=stop, duration=round(dur, 3),
            freq=call.get("freq"), emergency=bool(call.get("emergency")),
            text=" ".join(t for t in texts if t), model=args.model, device=self.model.model.device,
            proc_s=round(proc, 2), transcribed_at=time.time(), meta=call), rows)
        if shown:
            print("\n".join(shown), flush=True)
        self.done.add(key)
        if len(self.pending) > 3:
            log(f"warning: transcription backlog {len(self.pending)} calls (last {dur:.1f}s call took {proc:.1f}s)")
        return True

    def transcribe(self, audio, prompt):
        """Whisper segments for one call. If the GPU fails on it, tries the call on the CPU (unless
        --device gpu): if that works the GPU was the problem and the CPU model stays for good; if
        the CPU fails too the call was, so the GPU model stays and the CPU's error is raised."""
        args = self.args
        try:
            return transcribe(self.model, audio, prompt, args.beam_size, word_timestamps=True)
        except Exception as e:
            if self.model.model.device == "cpu" or args.device != "auto":
                raise
            log(f"warning: GPU transcription failed ({e!r}); trying this call on the CPU")
        cpu = load_model(args.model, args.compute_type, args.threads, device="cpu")
        try:
            segments = transcribe(cpu, audio, prompt, args.beam_size, word_timestamps=True)
        except Exception:
            log("warning: the CPU failed on this call too, so it isn't the GPU; staying on the GPU")
            raise
        log("warning: the CPU transcribed it; continuing on the CPU")
        self.model = cpu
        return segments

    def next_call(self, now):
        """(path, time first seen) of the next call to transcribe: live calls first (oldest first),
        then the startup backlog. (None, None) if nothing is ready."""
        ready = (p for p in sorted(self.pending, key=self.pending.get)
                 if self.retry_at.get(p, 0) <= now and wav_settled(p))
        path = next(ready, None)
        if path:
            self.retry_at.pop(path, None)
            return path, self.pending.pop(path)
        for p, t in list(self.pending.items()):
            if now - t > PENDING_TIMEOUT:
                log(f"warning: skipping {self.rel(p)}: no complete .wav after {PENDING_TIMEOUT}s")
                del self.pending[p]
                self.retry_at.pop(p, None)
        if self.backlog:
            return self.backlog.pop(), None
        return None, None

    def import_old_transcripts(self):
        """Import the transcripts.jsonl that earlier versions wrote, so --backfill doesn't transcribe every
        call again. Runs until it has finished once (marked by transcripts.jsonl.imported next to it), so
        an import that was stopped or crashed carries on at the next start; calls already in the
        database are skipped."""
        path = os.path.join(DATA_DIR, "transcripts.jsonl")
        marker = path + ".imported"
        if not os.path.exists(path) or os.path.exists(marker):
            return
        log(f"importing {path} first ({len(self.done)} calls already in the database)")

        def progress(n, total):
            self.heartbeat(time.time())
            if n % 10000 == 0:
                log(f"  imported {n}/{total} calls")
            return not self.stopping

        stats = scanner_db.import_jsonl(self.db, path, self.args.media_dir, progress=progress)
        log(f"imported {stats['calls']} calls ({stats['transmissions']} transmissions; "
            f"{stats['with_json']} with their call JSON)" + ("; stopped, the next start carries on" if stats["stopped"] else ""))
        self.done = scanner_db.done_calls(self.db)
        if not stats["stopped"]:
            with open(marker, "w") as f:
                f.write(f"{dt.datetime.now().isoformat(timespec='seconds')} imported {stats['calls']} calls\n")

    def run(self):
        args = self.args
        self.import_old_transcripts()
        if self.stopping:
            log("stopped during the import")
            return
        existing = [p for p in self.scanner.scan() if self.rel(p) not in self.done]
        if args.backfill:
            self.backlog = sorted(existing, key=mtime_of, reverse=True)
        log(f"watching {args.media_dir}: {len(existing)} untranscribed calls already there"
            + (" (transcribing them oldest first; new calls jump the queue)" if args.backfill
               else " (skipped; --backfill to include)"))
        self.model = load_model(args.model, args.compute_type, args.threads, args.device)

        last_scan = 0.0
        while not self.stopping:
            now = time.time()
            self.heartbeat(now)
            if not args.once and now - last_scan >= args.interval:
                last_scan = now
                for p in self.scanner.scan():
                    if self.rel(p) not in self.done:
                        self.pending.setdefault(p, now)
            path, seen_at = self.next_call(now)
            if path is None:
                if args.once and not self.pending:
                    break
                time.sleep(0.25)
                continue
            try:
                if not self.process(path):
                    if seen_at is None:
                        log(f"warning: skipping {self.rel(path)}: incomplete .wav")
                    else:  # look again shortly; next_call() gives up after PENDING_TIMEOUT
                        self.pending[path] = seen_at
                        self.retry_at[path] = time.time() + 2
            except Exception as e:  # keep watching even if one call's audio is bad
                log(f"error: {self.rel(path)}: {e!r}")
        log(f"stopped: {len(self.done)} calls in the database")


def healthcheck(path):
    """Exit status for Docker's HEALTHCHECK: 0 if the main loop touched `path` recently."""
    try:
        age = time.time() - os.stat(path).st_mtime
    except (OSError, TypeError):
        return 1
    return 0 if age < HEALTH_MAX_AGE else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--media-dir", default=os.path.join(DATA_DIR, "media"), help="trunk-recorder captureDir")
    ap.add_argument("--db", default=None, metavar="URL",
                    help="SQLAlchemy database URL (default: $SCANNER_DB_URL, else sqlite:///<data dir>/scanner.db)")
    ap.add_argument("--backfill", action="store_true",
                    help="also transcribe calls recorded before startup (oldest first; new calls jump the queue)")
    ap.add_argument("--once", action="store_true", help="transcribe all pending calls, then exit (implies --backfill)")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between scans for new calls")
    ap.add_argument("--model", default=os.environ.get("WHISPER_MODEL") or "large-v3")
    ap.add_argument("--device", choices=["auto", "gpu", "cpu"], default=os.environ.get("WHISPER_DEVICE") or "auto",
                    help="auto: the GPU if Whisper runs on it, else the CPU; gpu: fail without one "
                         "(default: $WHISPER_DEVICE, else auto)")
    ap.add_argument("--compute-type", help="default: float16 on a GPU, int8 on the CPU")
    ap.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 4) // 2), help="CPU threads")
    ap.add_argument("--beam-size", type=int, default=5)
    ap.add_argument("--min-dur", type=float, default=0.6, help="skip calls shorter than this (seconds)")
    ap.add_argument("--prompt", help="one initial prompt for every talkgroup (default: per talkgroup from --prompts)")
    ap.add_argument("--prompts", default=PROMPTS_FILE,
                    help="per-talkgroup prompts (JSON, re-read when it changes; DEFAULT_PROMPT if missing)")
    ap.add_argument("--context", type=int, default=0, metavar="N",
                    help="append the last N lines heard on the same talkgroup to the prompt")
    ap.add_argument("--context-window", type=float, default=300.0, metavar="SEC",
                    help="only use context lines from the last SEC seconds")
    ap.add_argument("--color", choices=["auto", "always", "never"], default="auto",
                    help="color console lines by talkgroup (auto: when stdout is a terminal and NO_COLOR is unset)")
    ap.add_argument("--health-file", default=os.environ.get("SCANNER_HEALTH_FILE"), metavar="FILE",
                    help="touch FILE every few seconds while running (default: $SCANNER_HEALTH_FILE, else off)")
    ap.add_argument("--healthcheck", action="store_true",
                    help=f"exit 0 if the health file was touched in the last {HEALTH_MAX_AGE}s, else 1")
    args = ap.parse_args()
    if args.healthcheck:
        sys.exit(healthcheck(args.health_file))
    if args.once:
        args.backfill = True

    os.makedirs(args.media_dir, exist_ok=True)
    transcriber = Transcriber(args)
    signal.signal(signal.SIGTERM, transcriber.stop)
    signal.signal(signal.SIGINT, transcriber.stop)
    transcriber.run()


if __name__ == "__main__":
    main()
