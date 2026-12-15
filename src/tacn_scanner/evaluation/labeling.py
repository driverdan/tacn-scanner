"""Labelling clips by ear: play each one and type what was said."""
import datetime as dt
import os
import re
import shutil
import subprocess
import tempfile

from tacn_scanner.evaluation.dataset import CallAudio, append_jsonl, latest_labels, read_jsonl, write_wav

LABEL_HELP = """\
Type what was said, editing the live transcript shown at the prompt (Ctrl-U clears the line).
Numbers can be digits or words. Use [?] for a word you can't make out.
Commands, alone (with or without the colon) or at the end of the line (the rest of the line is kept):
  :r replay   :c play the whole call   :n no speech (noise/tones only)
  :x unintelligible (left out of scoring)   :s skip for now   :q quit
"""


class Player:
    def __init__(self):
        cmds = (["paplay"], ["pw-play"], ["aplay", "-q"], ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"])
        self.cmd = next((c for c in cmds if shutil.which(c[0])), None)
        self.proc = self.tmp = None

    def play(self, audio):
        self.stop()
        if not self.cmd:
            print("  (no audio player found: install pulseaudio-utils or alsa-utils)")
            return
        fd, self.tmp = tempfile.mkstemp(prefix="testset-", suffix=".wav")
        os.close(fd)
        write_wav(self.tmp, audio)
        self.proc = subprocess.Popen(self.cmd + [self.tmp], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait()
        if self.tmp:
            try:
                os.unlink(self.tmp)
            except OSError:
                pass
        self.proc = self.tmp = None


_CMD = re.compile(r"(?::([rcnxsq])|^([rcnxsq]))\s*$", re.IGNORECASE)  # ":r" at the end, or a bare "r"


def label(d, blank):
    import readline  # gives input() line editing and the prefilled draft
    pool = read_jsonl(os.path.join(d, "clips.jsonl"))
    labels = latest_labels(d)
    todo = [c for c in pool if c["id"] not in labels]
    if not todo:
        print(f"nothing to label ({len(labels)} labelled); add clips with label --add 50")
        return
    print(LABEL_HELP)
    audio, player, done = CallAudio(d), Player(), 0
    try:
        for k, c in enumerate(todo, 1):
            clip = audio.clip(c)
            errs = c.get("error_count")
            print(f"\n[{k}/{len(todo)}] {c['tag'] or 'TG'} ({c['tgid']})"
                  + (f"  RID {c['rid']}" if c.get("rid") else "")
                  + f"  {c['end'] - c['start']:.1f}s  tx {c['tx'] + 1}/{c['n_tx']}"
                  + (f"  decode errors {errs}" if errs else "") + f"  {c['time'] or ''}")
            if blank:
                print(f"  live ({c['draft_model']}): {c['draft'] or '(empty)'}")
            player.play(clip)
            prefill = "" if blank else c["draft"]
            while True:
                readline.set_startup_hook(lambda: readline.insert_text(prefill))  # noqa: B023 (runs before the loop moves on)
                try:
                    line = input("> ")
                finally:
                    readline.set_startup_hook(None)
                m = _CMD.search(line)
                cmd, text = ((m.group(1) or m.group(2)).lower(), line[:m.start()].strip()) if m else (None, line.strip())
                if cmd in ("r", "c"):
                    player.play(clip if cmd == "r" else audio.call(c))
                    prefill = text
                    continue
                if cmd in ("s", "q"):
                    break
                if cmd == "n":
                    status, text = "noise", ""
                elif cmd == "x":
                    status, text = "unintelligible", ""
                elif not text:
                    print("  empty label; use :n if there's no speech")
                    prefill = ""
                    continue
                else:
                    status = "ok"
                append_jsonl(os.path.join(d, "labels.jsonl"), {
                    "id": c["id"], "status": status, "text": text,
                    "draft_shown": not blank, "labeled_at": dt.datetime.now().isoformat(timespec="seconds"),
                })
                done += 1
                break
            if cmd == "q":
                break
    except (KeyboardInterrupt, EOFError):
        print()
    finally:
        player.stop()
    print(f"labelled {done} this session; {len(labels) + done} of {len(pool)} clips done")
