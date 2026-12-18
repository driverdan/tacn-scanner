"""Copying trunk-recorder's calls into the media archive, the permanent copy, from which they are then
transcribed and served. trunk-recorder's own media dir is treated as temporary: it is only read.

The Archiver runs in its own thread. It finds calls on the source with a CallScanner, copies each complete
one (WAV first, then JSON, each through a hidden `.part` file renamed into place) and queues it in
`pending_calls` for the transcriber's main loop. The row is inserted before the JSON is written and marked
ready after, so a JSON in the archive always has a row, and the main loop takes only ready rows. A call is
archived when the archive holds its JSON and a complete WAV: what a pruner of the source may rely on.

Calls found by the first scan are "old": copied after new ones, newest first, and transcribed only with
--backfill. An archive that can't be reached, or is full, pauses the thread until it is back; any other
problem with one call delays only that call."""
import errno
import heapq
import itertools
import json
import os
import shutil
import threading
import time

from tacn_scanner.calls import name_start_time, wav_of
from tacn_scanner.db.store import add_pending, mark_ready, pending_state, unready_pending
from tacn_scanner.transcriber.console import log
from tacn_scanner.transcriber.discovery import CallScanner, mtime_of

WAV_WAIT = 120          # seconds a new call may wait for a complete WAV (as the main loop's PENDING_TIMEOUT)
RECENT = 600            # an old call this close to the first scan's newest JSON may still be in flight
RETRY_MIN, RETRY_MAX = 60, 1800  # per-call backoff, seconds
RELOG = 3600            # a call that keeps failing is logged again this often
MAX_ERRORS = 20         # per RELOG: more per-call errors than this are counted, not logged one by one
OUTAGE_CHECK = 30       # seconds between checks while the archive is unavailable
PROBE = ".tacn-scanner-probe"
FULL = {errno.ENOSPC, errno.EROFS, errno.EDQUOT}  # a write that fails like this means the archive is unusable


class ArchiveDown(Exception):
    """The archive can't be reached or written to."""


class StillWriting(Exception):
    """The source file changed while it was being copied."""


def wav_complete(path):
    """True if `path` is a WAV whose RIFF size matches the file's length (trunk-recorder's are written whole,
    so a shorter file is still being copied in or was cut short)."""
    try:
        size = os.stat(path).st_size
        with open(path, "rb") as f:
            head = f.read(12)
    except FileNotFoundError:
        return False
    return (len(head) == 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
            and int.from_bytes(head[4:8], "little") == size - 8)


def probe(root):
    """Raise ArchiveDown unless `root` can be read and written (a stat alone misses a full or read-only share)."""
    # One file per thread: the archiver and the main loop may probe at the same moment.
    path = os.path.join(root, f"{PROBE}-{os.getpid()}-{threading.get_ident()}")
    try:
        os.stat(root)
        with open(path, "wb") as f:
            f.write(b"ok\n")
            f.flush()
            os.fsync(f.fileno())
        os.unlink(path)
    except OSError as e:
        raise ArchiveDown(f"{root}: {e}") from e


def is_down(root, error=None):
    """Whether an error (or a probe) says the archive as a whole is unavailable, rather than one file. A full
    or read-only error counts when it names no file or a file in the archive."""
    if isinstance(error, OSError) and error.errno in FULL:
        name = error.filename
        if not isinstance(name, (str, bytes)) or os.path.abspath(os.fsdecode(name)).startswith(
                os.path.abspath(root) + os.sep):
            return True
    try:
        probe(root)
    except ArchiveDown:
        return True
    return False


class Outage:
    """Waits out an unavailable archive. It logs once when the outage starts and once when it ends, which is
    the first time the caller reports success with ok(): a full share can pass the small probe and still
    fail the next copy, and that is the same outage, not a new one."""

    def __init__(self, root, who, stop, clock=time.monotonic, check=OUTAGE_CHECK, tick=None):
        self.root, self.who, self.stop, self.clock, self.check, self.tick = root, who, stop, clock, check, tick
        self.since = None   # when the current outage started; None when there is none

    def wait(self, error):
        """Block until the archive passes the probe again (True), or until stopped (False)."""
        if self.since is None:
            self.since = self.clock()
            log(f"warning: media archive unavailable ({error}); {self.who} paused until it is back")
        next_check = self.clock() + self.check
        while not self.stop():
            if self.tick:
                self.tick()
            if self.clock() >= next_check:
                try:
                    probe(self.root)
                except ArchiveDown:
                    next_check = self.clock() + self.check
                else:
                    return True
            time.sleep(min(1.0, max(0.0, next_check - self.clock())) or 0.05)
        return False

    def ok(self):
        """The archive worked: end the outage, if there was one."""
        if self.since is not None:
            log(f"media archive available again after {self.clock() - self.since:.0f}s; {self.who} resumed")
            self.since = None


def copy_into(src, dst, data=None):
    """Copy `src` (or write `data`, read from `src` earlier) to `dst` through a hidden .part file in dst's
    directory: flushed, checked against the source's size, then renamed into place, so `dst` is never
    partly written, and no .part is left behind. Carries the source's mtime over where the destination
    allows it. With `data`, the source isn't compared at all, and may even have gone: `data` is complete."""
    d = os.path.dirname(dst)
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, "." + os.path.basename(dst) + ".part")
    try:
        if data is None:
            before = os.stat(src)
            with open(tmp, "wb") as out, open(src, "rb") as f:
                shutil.copyfileobj(f, out, 1 << 20)
                out.flush()
                os.fsync(out.fileno())
            after = os.stat(src)
            if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
                    or os.stat(tmp).st_size != after.st_size):
                raise StillWriting(src)
        else:
            with open(tmp, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            try:
                after = os.stat(src)  # only for its mtime
            except OSError:
                after = None
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if after is not None:
        try:
            os.utime(dst, ns=(after.st_atime_ns, after.st_mtime_ns))
        except OSError:
            pass  # some shares don't let the client set times


class Archiver:
    """Copies calls from `source` (trunk-recorder's media dir) to `archive` and queues them in `engine`'s
    pending_calls. `done` is the set of json_paths already stored (the main loop's, which it keeps adding
    to). Run it with start(); it stops when `stop` is set. With once=True it makes one pass over the
    source, giving each call one try, and then sets `finished`."""

    def __init__(self, source, archive, engine, done, stop, once=False, interval=1.0, clock=time.monotonic):
        self.source, self.archive, self.db, self.done = source, archive, engine, done
        self.stop, self.once, self.interval, self.clock = stop, once, interval, clock
        self.scanner = CallScanner(source)
        self.outage = Outage(archive, "archiving", stop.is_set, clock)
        self.finished = threading.Event()
        self.error = None          # an exception that ended the thread
        self.thread = None
        self.first = True          # the next scan is the first: what it finds is old
        self.new = []              # new calls' paths, in the order found
        self.old = []              # old calls' paths, oldest first (popped from the end: newest first)
        self.retry = {}            # path -> [next try, old, first seen, delay, last logged, why] (waits and backoff)
        self.due = ([], [])        # heaps of (next try, n, path) for new and old retries (stale entries skipped)
        self.seq = itertools.count()
        self.errors = [None, 0, 0]  # per-call error logging: [window start, logged in it, not logged]
        self.listings = {}         # archive dir -> names in it, for the old pass
        self.newest_old = 0.0      # the first scan's newest JSON mtime
        self.last_scan = None
        self.source_down = False   # the source couldn't be read at the first scan (logged once)

    # The thread.

    def start(self):
        self.thread = threading.Thread(target=self.run, name="archiver", daemon=True)
        self.thread.start()

    def alive(self):
        return self.thread is not None and self.thread.is_alive()

    def run(self):
        try:
            self.recover()
            while not self.stop.is_set():
                if not self.step():
                    if self.once and self.idle():
                        break
                    self.stop.wait(0.25)
        except Exception as e:
            self.error = e
            log(f"error: the archiver stopped: {e!r}")
            raise
        finally:
            self.report_errors(self.clock(), force=True)
            if self.error is None:
                self.finished.set()

    def recover(self):
        """Rows left unready by a kill after the JSON was written: ready them if the archive has the call
        complete. Their source may be pruned already, so the archive is the only place to look. Also removes
        probe files that earlier processes left behind (killed between writing and deleting one)."""
        try:
            mine = f"{PROBE}-{os.getpid()}-"
            for name in os.listdir(self.archive):
                if name.startswith(PROBE + "-") and not name.startswith(mine):
                    os.unlink(os.path.join(self.archive, name))
        except OSError:
            pass  # an outage: the loop below and the first copy will notice
        for rel in unready_pending(self.db):
            while not self.stop.is_set():
                dst = os.path.join(self.archive, rel)
                try:
                    try:
                        os.stat(dst)  # not os.path.exists(), which says False for an outage too
                    except FileNotFoundError:
                        break  # the JSON never got there: the call is still on the source
                    if wav_complete(wav_of(dst)):
                        mark_ready(self.db, rel)
                    break
                except OSError as e:
                    if not is_down(self.archive, e):
                        log(f"error: checking {rel} in the archive: {e!r}")
                        break
                    self.outage.wait(e)

    def idle(self):
        return not self.first and not self.new and not self.old and not self.retry

    # One step: scan if due, then handle at most one call. True if a call was handled.

    def scan(self):
        found = self.scanner.scan()
        if self.first and (self.scanner.failed or not os.path.isdir(self.source)):
            # The first scan decides what is old: not from a source that can't be read (or only in part),
            # or everything missed now would come later as new. Start over with a fresh scanner.
            self.scanner = CallScanner(self.source)
            if self.once:
                log(f"error: can't read {self.source}; nothing archived in this run")
                self.first = False
                return
            if not self.source_down:
                log(f"warning: can't read all of {self.source}; archiving waits for it")
            self.source_down = True
            return
        if self.source_down:
            log(f"{self.source} readable again; archiving")
            self.source_down = False
        if self.first:
            self.first = False
            self.newest_old = max((mtime_of(p) for p in self.recent(found)), default=0.0)
            self.old = sorted(found, key=self.start_of)
            log(f"archiving to {self.archive}: {len(found)} calls on {self.source} to check")
        else:
            self.new.extend(found)

    @staticmethod
    def recent(paths):
        """The paths whose names say they are the newest, plus any whose names say nothing: stat'ing every
        path for its mtime would be slow on NFS."""
        if not paths:
            return []
        latest = max((name_start_time(p) or 0.0) for p in paths)
        return [p for p in paths if (name_start_time(p) or latest) >= latest - RECENT]

    def start_of(self, path):
        t = name_start_time(path)
        return t if t is not None else mtime_of(path)

    def report_errors(self, now, force=False):
        """Log how many calls' errors weren't logged, once their hour is over (or now, if `force`)."""
        w = self.errors
        if w[2] and (force or now - w[0] >= RELOG):
            log(f"error: {w[2]} more calls failed to archive (not logged one by one)")
            w[:] = [now, 0, 0]

    def step(self):
        now = self.clock()
        self.report_errors(now)
        scan_due = self.last_scan is None or now - self.last_scan >= self.interval
        if scan_due and (self.first or not self.once):  # --once: the first scan only
            self.last_scan = now
            self.scan()
        path, old, first_seen, retry = self.next_call(now)
        if path is None:
            if not self.old and self.listings:
                self.listings = {}  # the old pass is over; new calls are never archived already
            return False
        self.handle(path, old, first_seen, retry)
        return True

    def schedule(self, path, record):
        self.retry[path] = record
        heapq.heappush(self.due[1 if record[1] else 0], (record[0], next(self.seq), path))

    def next_call(self, now):
        """(path, old, first seen, retry record) of the next call: new ones, then retries that are due (new
        before old), then old ones newest first."""
        if self.new:
            return self.new.pop(0), False, now, None
        for heap in self.due:
            while heap and heap[0][0] <= now:
                t, _, p = heapq.heappop(heap)
                r = self.retry.get(p)
                if r is not None and r[0] == t:
                    del self.retry[p]
                    return p, r[1], r[2], r
        if self.old:
            return self.old.pop(), True, None, None
        return None, None, None, None

    def handle(self, path, old, first_seen, retry):
        rel = os.path.relpath(path, self.source)
        now = self.clock()
        try:
            result, why = self.archive_call(path, rel, old)
        except StillWriting:
            result, why = "wait", "the source changed while it was copied"
        except Exception as e:
            if isinstance(e, ArchiveDown) or (isinstance(e, OSError) and is_down(self.archive, e)):
                self.schedule(path, [now, old, first_seen, None, None, None])  # again once the archive is back
                self.outage.wait(e)
            else:
                self.failed(path, rel, old, first_seen, retry, e)
            return
        if result == "done":
            self.outage.ok()
        elif result == "wait":
            self.waiting(path, rel, old, first_seen, now, why)

    def waiting(self, path, rel, old, first_seen, now, why):
        """The call isn't complete yet (`why`): try again shortly, within limits."""
        if first_seen is None:  # an old call, tried for the first time
            if mtime_of(path) < self.newest_old - RECENT:
                log(f"warning: not archiving {rel}: {why}")
                return
            first_seen = now  # in flight at startup
        if now - first_seen > WAV_WAIT:
            log(f"warning: not archiving {rel}: {why} after {WAV_WAIT}s")
            return
        self.schedule(path, [now + 2, old, first_seen, None, None, why])

    def failed(self, path, rel, old, first_seen, retry, e):
        """A problem with this call alone: back off, from RETRY_MIN to RETRY_MAX, logging now and then (and
        at most MAX_ERRORS calls' errors per RELOG, so a failing source doesn't log every call)."""
        now = self.clock()
        delay = min(RETRY_MAX, retry[3] * 2) if retry and retry[3] else RETRY_MIN
        last = retry[4] if retry else None
        if last is None or now - last >= RELOG:
            last = now
            window = self.errors
            if window[0] is None or now - window[0] >= RELOG:
                self.report_errors(now, force=True)
                window[:] = [now, 0, 0]
            if window[1] < MAX_ERRORS:
                window[1] += 1
                log(f"error: archiving {rel}: {e!r}" + ("" if self.once else f" (retrying in {delay:.0f}s)"))
            else:
                window[2] += 1
        if self.once:
            return  # one try per call in a one-off run
        self.schedule(path, [now + delay, old, first_seen, delay, last, None])

    # Archiving one call.

    def listed(self, d):
        """The names in archive directory `d`, listed once during the old pass."""
        if d not in self.listings:
            try:
                self.listings[d] = set(os.listdir(d))
            except FileNotFoundError:
                self.listings[d] = set()
        return self.listings[d]

    def archived(self, path, rel):
        """For an old call: True if the archive already has it complete and it is queued or stored (queuing
        it if it isn't), from names alone where it can: no read of the source's JSON. None if the archive has
        it, but with a WAV cut short."""
        dst = os.path.join(self.archive, rel)
        dst_wav = wav_of(dst)
        names = self.listed(os.path.dirname(dst))
        if os.path.basename(dst) not in names or os.path.basename(dst_wav) not in names:
            return False
        if rel in self.done or pending_state(self.db, rel):
            return True
        if not wav_complete(dst_wav):
            return None  # a copy cut short: copy it again
        add_pending(self.db, rel, self.start_of(path), old=True)  # archived but not queued (by hand?)
        mark_ready(self.db, rel)
        return True

    def archive_call(self, path, rel, old):
        """Archive one call. ("done", None) if it is archived and queued (or already was), ("wait", why) if it
        isn't complete yet, ("skip", None) if it can't be (logged). Raises ArchiveDown, StillWriting or OSError."""
        state = self.archived(path, rel) if old else False
        if state:
            return "done", None
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:  # gone from the source (pruned): whatever happened to it is final
            if state is None:
                log(f"warning: not archiving {rel}: the archive's .wav is incomplete and the source is gone")
            return "skip", None
        try:
            call = json.loads(data)
        except ValueError:  # cut short (being written?), or not even text
            return "wait", "no valid JSON"
        if not isinstance(call, dict):
            log(f"warning: not archiving {rel}: not a call JSON")
            return "skip", None
        dst = os.path.join(self.archive, rel)
        dst_wav, src_wav = wav_of(dst), wav_of(path)
        if not wav_complete(src_wav):
            return "wait", "no complete .wav"
        copy_into(src_wav, dst_wav)
        if rel not in self.done:
            add_pending(self.db, rel, self.start_of(path), old=old)
        copy_into(path, dst, data)
        mark_ready(self.db, rel)
        if old:
            self.listed(os.path.dirname(dst)).update((os.path.basename(dst), os.path.basename(dst_wav)))
        return "done", None
