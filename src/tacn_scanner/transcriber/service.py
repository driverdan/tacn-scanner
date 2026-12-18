"""The transcriber's main loop: watch for finished calls, transcribe each one and store it in the database.

With a media archive (--archive-dir), an Archiver thread (archive.py) copies calls there and queues them in
pending_calls, and the main loop takes its calls from that table and reads them from the archive."""
import datetime as dt
import json
import os
import signal
import threading
import time
import wave

from tacn_scanner.calls import call_start_time, call_stop_time, load_call, transmissions, wav_of
from tacn_scanner.db.engine import make_engine
from tacn_scanner.db.import_jsonl import import_jsonl
from tacn_scanner.db.models import Call, Transmission
from tacn_scanner.db.store import count_pending, done_calls, mark_all_old, next_pending, remove_pending, save_call, set_aside
from tacn_scanner.db.talkgroups import TalkgroupSync
from tacn_scanner.settings import DATA_DIR
from tacn_scanner.transcriber.archive import MAX_ERRORS, RELOG, Archiver, Outage, is_down
from tacn_scanner.transcriber.audio import read_wav
from tacn_scanner.transcriber.console import TalkgroupColors, log, use_color
from tacn_scanner.transcriber.discovery import CallScanner, mtime_of, wav_settled
from tacn_scanner.transcriber.prompts import Prompts
from tacn_scanner.transcriber.text import tx_words, words_text
from tacn_scanner.transcriber.whisper import load_model, transcribe

PENDING_TIMEOUT = 120  # seconds a new call may wait for its WAV


class Transcriber:
    """Watches a trunk-recorder media dir and stores each finished call and its transmissions in the
    database. Calls already in the database are skipped."""

    def __init__(self, args):
        self.args = args
        self.db = make_engine(args.db)
        self.talkgroups = TalkgroupSync(self.db)
        self.talkgroups.check()
        self.colors = TalkgroupColors() if use_color(args.color) else None
        self.prompts = Prompts(None if args.prompt is not None else args.prompts, args.context, args.context_window)
        if args.prompt is not None:
            self.prompts.default = args.prompt
        # With an archive, calls are read from (and their paths stored relative to) the archive; the media dir
        # is only read, by the archiver.
        self.archive = args.archive_dir or None
        self.media_dir = self.archive or args.media_dir
        self.scanner = None if self.archive else CallScanner(args.media_dir)
        self.archiver = None
        self.run_id = time.time()
        self.aside_log = [None, 0, 0]  # [window start, logged in it, not logged]: see note_aside()
        self.stop_event = threading.Event()
        self.done = done_calls(self.db)
        # trunk-recorder writes the call JSON first, then copies the WAV in from its temp dir, so a new
        # call waits in `pending` until its WAV exists and has stopped changing.
        self.pending = {}     # call JSON -> time first seen
        self.retry_at = {}    # call JSON -> earliest time to try a half-written WAV again
        self.backlog = []     # calls from before startup, newest first (popped oldest first)
        self.model = None
        self.stopping = False
        self.last_beat = 0.0

    def rel(self, path):
        return os.path.relpath(path, self.media_dir)

    def stop(self, signum=None, _frame=None):
        if not self.stopping:
            log(f"{signal.Signals(signum).name if signum else 'stop'} received: finishing the current call, then exiting")
        self.stopping = True
        self.stop_event.set()

    def skipped(self, key):
        """Finished with a call without storing it (already stored, or not one to transcribe)."""
        if self.archive:
            remove_pending(self.db, key)
        return True

    def set_aside(self, key, why):
        """With an archive: leave a call (and its row) for the next start, without blocking the others: its
        row is marked with this run's id, which next_pending() skips."""
        self.note_aside(f"leaving {key} for the next start: {why}")
        try:
            set_aside(self.db, key, self.run_id)
        except Exception as e:  # the database itself failing (locked, disk full): wait, then carry on
            log(f"error: can't set {key} aside in the database ({e!r}); waiting 5s")
            self.stop_event.wait(5)
        return True

    def note_aside(self, msg, now=None):
        """Log a call set aside, but at most MAX_ERRORS an hour: an archive that has lost its files would
        otherwise log every waiting call, then the number not logged."""
        now = time.monotonic() if now is None else now
        w = self.aside_log
        if w[0] is None or now - w[0] >= RELOG:
            self.report_aside(now, force=True)
            w[:] = [now, 0, 0]
        if w[1] < MAX_ERRORS:
            w[1] += 1
            log(f"warning: {msg}")
        else:
            w[2] += 1

    def report_aside(self, now, force=False):
        """Log how many set-aside calls weren't logged, once their hour is over (or now, if `force`)."""
        w = self.aside_log
        if w[2] and (force or now - w[0] >= RELOG):
            log(f"warning: {w[2]} more calls left for the next start (not logged one by one)")
            w[:] = [now, 0, 0]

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
            return self.skipped(key)
        try:
            call = load_call(path)
        except (FileNotFoundError, json.JSONDecodeError) as e:
            if self.archive:  # its row stays: a missing file never empties the queue
                return self.set_aside(key, e)
            log(f"warning: skipping {key}: {e}")
            return True
        except OSError as e:
            if self.archive:
                raise  # run() tells an outage from a problem with this file
            log(f"warning: skipping {key}: {e}")
            return True
        if not isinstance(call, dict):
            log(f"warning: skipping {key}: not a call JSON")
            return self.skipped(key)
        if call.get("encrypted"):
            return self.skipped(key)
        tg, tag = call.get("talkgroup"), call.get("talkgroup_tag") or ""
        if type(tg) is not int:  # calls.tgid can't be empty: don't spend Whisper on a call that can't be stored
            log(f"warning: skipping {key}: talkgroup {tg!r} is not a number")
            return self.skipped(key)
        audio_path = wav_of(path)
        try:
            os.stat(audio_path)  # not os.path.exists(), which says False for any error, an outage included
        except OSError as e:
            if not self.archive:
                log(f"warning: skipping {key}: no .wav (is compressWav on?)")
                return True
            if not isinstance(e, FileNotFoundError):
                raise  # run_archived() tells an outage from a problem with this file
            return self.set_aside(key, "no .wav in the archive")

        txs = transmissions(call)
        t_call = call_start_time(call)
        started = time.time()
        try:
            audio = read_wav(audio_path)
        except (EOFError, wave.Error) as e:
            if self.archive:  # archived WAVs are complete: this one is damaged
                return self.set_aside(key, f"unreadable .wav ({e!r})")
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
            rows.append(Transmission(
                idx=i, tgid=tg, start_time=t_call + pos, offset=round(pos, 3), duration=round(length, 2),
                rid=rid, freq=freq, error_count=errs, text=text,
                words=[[w.strip(), round(p, 3)] for w, p in ws] if text else []))
            if text:
                ts = dt.datetime.fromtimestamp(t_call + pos)
                header = (f"[{ts:%H:%M:%S}] {label}" + (f" ({tg})" if tag else "")
                          + (f" RID {rid}" if rid else "") + ":")
                shown.append(self.colors.paint(tg, header, text) if self.colors else f"{header} {text}")
        stop = call_stop_time(call)
        # One transaction per call, so a kill mid-call can't leave half of a call behind.
        self.talkgroups.check()
        save_call(self.db, Call(
            json_path=key, audio_path=self.rel(audio_path), audio_type="wav", system=call.get("short_name"),
            tgid=tg, talkgroup_tag=tag, start_time=t_call, stop_time=stop, duration=round(dur, 3),
            freq=call.get("freq"), emergency=bool(call.get("emergency")),
            text=" ".join(t for t in texts if t), model=args.model, device=self.model.model.device,
            proc_s=round(proc, 2), transcribed_at=time.time(), meta=call), rows)
        if shown:
            print("\n".join(shown), flush=True)
        self.done.add(key)
        backlog = count_pending(self.db, old=False, run=self.run_id) if self.archive else len(self.pending)
        if backlog > 3:
            log(f"warning: transcription backlog {backlog} calls (last {dur:.1f}s call took {proc:.1f}s)")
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

        stats = import_jsonl(self.db, path, self.args.media_dir, progress=progress)
        log(f"imported {stats['calls']} calls ({stats['transmissions']} transmissions; "
            f"{stats['with_json']} with their call JSON)" + ("; stopped, the next start carries on" if stats["stopped"] else ""))
        self.done = done_calls(self.db)
        if not stats["stopped"]:
            with open(marker, "w") as f:
                f.write(f"{dt.datetime.now().isoformat(timespec='seconds')} imported {stats['calls']} calls\n")

    def run(self):
        args = self.args
        self.import_old_transcripts()
        if self.stopping:
            log("stopped during the import")
            return
        if self.archive:
            return self.run_archived()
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

    def next_archived(self):
        """The next archived call to transcribe: new ones first, then (with --backfill) old ones."""
        key = next_pending(self.db, old=False, run=self.run_id)
        if key is None and self.args.backfill:
            key = next_pending(self.db, old=True, run=self.run_id)
        return key

    def run_archived(self):
        """The main loop with an archive: the Archiver thread copies calls and queues them in pending_calls,
        and this loop transcribes them from the archive. Exits with status 1 if the archiver thread dies."""
        args = self.args
        mark_all_old(self.db)  # rows from before this start wait behind new calls (and for --backfill)
        waiting = count_pending(self.db, old=True)
        self.archiver = Archiver(args.media_dir, self.archive, self.db, self.done, self.stop_event,
                                 once=args.once, interval=args.interval)
        self.archiver.start()
        log(f"copying calls from {args.media_dir} to {self.archive} and transcribing them from there; "
            f"{waiting} archived calls waiting from before"
            + (" (transcribing them oldest first; new calls jump the queue)" if args.backfill
               else " (skipped; --backfill to include)"))
        self.model = load_model(args.model, args.compute_type, args.threads, args.device)
        # An outage wait also ends if the archiver dies meanwhile, so that the check below sees it.
        outage = Outage(self.archive, "transcription",
                        lambda: self.stopping or not (self.archiver.alive() or self.archiver.finished.is_set()),
                        tick=lambda: self.heartbeat(time.time()))
        while not self.stopping:
            self.heartbeat(time.time())
            self.report_aside(time.monotonic())
            if not self.archiver.alive() and not self.archiver.finished.is_set():
                log(f"error: the archiver thread died ({self.archiver.error!r}); exiting so that the container restarts")
                raise SystemExit(1)
            key = self.next_archived()
            if key is None and args.once and self.archiver.finished.is_set():
                key = self.next_archived()  # once more, now that the archiver has finished
                if key is None:
                    break
            if key is None:
                self.stop_event.wait(max(0.05, args.interval))
                continue
            try:
                self.process(os.path.join(self.archive, key))
                outage.ok()
            except OSError as e:
                if is_down(self.archive, e):
                    outage.wait(e)  # then the same call again
                else:
                    self.set_aside(key, f"error {e!r}")
            except Exception as e:  # keep going even if one call's audio is bad; tried again at the next start
                self.set_aside(key, f"error {e!r}")
        self.stop_event.set()
        if self.archiver.thread:
            self.archiver.thread.join(timeout=30)
        self.report_aside(time.monotonic(), force=True)
        log(f"stopped: {len(self.done)} calls in the database")
