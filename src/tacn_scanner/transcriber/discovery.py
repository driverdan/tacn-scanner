"""Finding new calls under trunk-recorder's media dir, and telling when their audio has been written."""
import os
import time

from tacn_scanner.calls import wav_of


def wav_settled(json_path, quiet=2.0):
    """True once the call's WAV exists and hasn't been written to for `quiet` seconds."""
    try:
        return time.time() - os.stat(wav_of(json_path)).st_mtime > quiet
    except FileNotFoundError:
        return False


def mtime_of(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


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
        self.failed = False  # the last scan couldn't read some directory (other than one removed meanwhile)

    def scan(self):
        """The paths of call JSONs not returned by an earlier scan."""
        found, visited, now = [], set(), self.clock()
        self.failed = False
        stack = [self.root]
        while stack:
            d = stack.pop()
            try:
                mtime = os.stat(d).st_mtime_ns
            except OSError as e:  # removed since it was listed, or unreadable
                self.failed |= not isinstance(e, FileNotFoundError)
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
            except OSError as e:
                self.failed |= not isinstance(e, FileNotFoundError)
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
