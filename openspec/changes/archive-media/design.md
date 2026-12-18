# Design

## Context

See proposal.md for the motivation. What shapes the approach:

- **Transcriber loop:** `Transcriber.run()` is one thread: scan, then one Whisper call (3–4 s each).
  - `CallScanner` finds new JSONs on the NFS volume cheaply.
  - New calls (`pending`) go before the startup `backlog`.
  - Any exception from `process()` drops the call until the next start.
- **Paths:** `json_path` and `audio_path` are relative to the media directory, and `json_path` is how finished calls are recognised.
- **API:** it reads `$SCANNER_MEDIA_DIR`, else `/data/media`, and answers 404 when `os.path.isfile` is false, which an outage also makes it.
- **The share today:** it is mounted on the desktop through GVfs, a FUSE mount private to the login session, which containers can't use.
- **Existing archive contents:** the share already has a `tacn/2026/11/…` tree in the same layout as trunk-recorder's.
- **SDR machine (2026-12-17):** about 140,000 WAVs, all from December. About 112,000 aren't in this machine's database, which stops on December 11.
- **WAV layout:** trunk-recorder's WAVs have a `LIST` chunk before `data`. In all 272 test set WAVs, the RIFF size equals the file size minus 8.

## Goals / Non-Goals

**Goals:**
- A later pruner can use one rule: a call whose JSON is in the archive can be deleted from trunk-recorder's storage.
- Existing database rows and the API's code stay as they are.
- Without the override, both machines behave as before.

**Non-Goals:**
- **Files put into the archive by hand.** They aren't found. To transcribe them, run the transcriber once with `--media-dir` at the archive and no archive directory.
- **Copies made by hand before this change.** They aren't checked for completeness.
- **Calls that are never archived** (no complete WAV, or a JSON that isn't a call). They stay on trunk-recorder's storage, and a warning is logged at each start. Deciding what to do with them is the pruner's job.

## Decisions

### An optional `compose.archive.yaml` override
It follows the pattern of `compose.usb.yaml` and `compose.rocm.yaml`. It defines the volume:
```yaml
media-archive:
  driver: local
  driver_opts:
    type: "${MEDIA_ARCHIVE_TYPE:?…}"
    device: "${MEDIA_ARCHIVE_DEVICE:?…}"
    o: "${MEDIA_ARCHIVE_OPTS:-}"
```
It also mounts the volume:
- **Transcriber:** `media-archive:/archive`, with `SCANNER_ARCHIVE_DIR=/archive`. `trunk-recorder-media` stays read-only at `/data/media`.
- **API:** `media-archive:/data/media:ro`. In the merged file this replaces the `trunk-recorder-media` mount at the same target, so the API's code and settings don't change. A task confirms how Compose merges them.

Enabling it means adding the file to `COMPOSE_FILE` in `.env` on the transcriber's machine.

*Alternative:* put the volume in `compose.yaml` with default values. Those defaults would mount a share that fails without credentials, so the transcriber and API wouldn't start until it was configured. Keeping the volume out of the base file also keeps the SDR machine away from it.

### Settings in `.env`
- **Why `.env`:** Compose doesn't interpolate from a service's `env_file`. `.env` is ignored by git, but it is mode 664 today, so the README tells the operator to `chmod 600` it.
- **SMB example:** `MEDIA_ARCHIVE_TYPE=cifs`, `MEDIA_ARCHIVE_DEVICE=//192.168.8.96/Scanner`, `MEDIA_ARCHIVE_OPTS='username=…,password=…,uid=1000,gid=1000,vers=3.0'`. The uid and gid must match `SCANNER_UID`/`SCANNER_GID`.
- **Local directory:** `none`, its path, and `bind`.
- **IP address, not a name:** `.local` names need mDNS, which dockerd may not have.
- **Password limits:**
  - Docker mounts without the `mount.cifs` helper, so `credentials=FILE` doesn't work.
  - The password is visible in `docker volume inspect` and `docker compose config`.
  - A comma in it is unsupported, and so is a `'`. `.env` needs single quotes around a value with `$` or `#`.

### An archiver thread, and the database as the queue
```
CallScanner(source) -> Archiver thread -> copy to archive -> pending_calls row -> main loop (Whisper) -> calls
                                                             (the only queue)     reads the archive
```
- **Archiver:** a new `transcriber/archive.py` holds the `Archiver`. When an archive is configured, it owns the `CallScanner` on the source; the main loop no longer scans.
- **Main loop:** it takes its next call from `pending_calls`, polling every `--interval`, and skips the WAV-settling check, since an archived call is complete. Without an archive, it scans the source as it does now.
- **Why a thread:** the current backlog is 4–5 days of Whisper. One thread is enough at under 10,000 calls a day.
- **Why no in-memory handoff:** the table already has to hold the queue across restarts. With a single queue there is one path for new and old calls, and the threads share nothing in memory but a stop flag and a "finished" flag.
- **Archiver failure:** an exception while handling one call is that call's error (see Errors). An exception outside a call ends the thread; the main loop then logs it and exits with status 1, so `restart: unless-stopped` restarts the container.

*Alternative:* the archiver as its own Compose service, sharing only the database. Copying would then survive transcriber rebuilds and GPU crashes, and a crash would restart only it. Not chosen, because the request was for the transcriber to do the copying, and it adds a fifth service and image. The table-as-queue design allows a later move.

*Alternative:* have the main loop watch the archive itself. That would mean listing a tree that grows by about 6 million files a year over SMB at each start, and day directories of up to 20,000 entries on every change.

### New and old calls
- **The split:** at startup, before the archiver starts, every row is marked `old`. The archiver's first scan finds old calls; every later scan finds new ones. The first scan is repeated until it has read the whole source without an error, so a source that is down (or partly unreadable) at startup doesn't turn the calls it missed into new ones.
- **Archiver order:** new calls first, by when they were found. Then old calls, newest first, so the audio most likely to be played is archived soonest.
- **Main loop order:** new rows first, then, only with `--backfill`, old rows, each oldest first, as today.
- **Ordering by time:** both orders use the call's start time from its file name. The pattern moves from `db/import_jsonl.py` (`_KEY`) to a public helper in `calls.py`, which saves 140,000 `stat`s over NFS. A name that doesn't match falls back to the JSON's mtime.
- **Calls waiting on their WAV:** the archiver keeps them in a list with retry times, so they don't block other copies.
  - A new call waits up to two minutes from when its JSON was found.
  - So does an old call whose JSON's mtime is within ten minutes of the newest mtime in the first scan, to catch a call in flight at startup. Comparing two of the source's own times avoids any clock skew between the machines.
  - Older calls without a complete WAV are logged and skipped at once, as `process()` does today.

### Copying one call
0. For an old call, first check from names alone whether it is archived already (see Recognising archived calls); if so, nothing is read from the source.
1. Read and parse the JSON. If it doesn't parse, treat it like an incomplete WAV (it may be mid-write); if it isn't an object, warn and stop.
2. Check that the WAV is complete: its RIFF size equals the file size minus 8. This is stricter than `read_wav()`, which accepts truncated data. A task first checks that rule on a sample of the SDR machine's WAVs.
3. Copy the WAV to `.<name>.part` in the destination directory and `fsync` it. Check that it matches the source's size both before and after the copy, then rename it into place.
4. Insert a `pending_calls` row with `ready` false, unless the call is already in `calls` or has a row. Every call gets one: `process()` decides what to skip, so the archiver doesn't keep a second copy of those rules.
5. Write the JSON bytes that were read in step 1 the same way.
6. Set the row's `ready`.

- **Why `ready`:** the main loop takes only ready rows, so it never sees a call whose JSON isn't there yet. A row inserted before the JSON means a JSON in the archive always has a row, even after a kill.
- **After a kill between steps 4 and 6:** at the next start, before scanning, the archiver readies every unready row whose JSON and complete WAV are in the archive, since the source may be pruned by then. If the JSON never got there, the call is still on the source (a pruner only deletes archived calls), and the archiver copies it again.
- **Modification times** are carried over where the share allows it.
- **A `.part` left by a kill** is overwritten by the retry.

### Recognising archived calls
- **The check:** for each source directory, the archiver lists the matching archive directory once and treats a call as archived when both names are there. This replaces a network round trip per file for 140,000 calls. After that it tracks its own copies.
- **Archived but untracked:** a call found archived that is in neither `calls` nor `pending_calls` is checked before it gets a row. Its archived WAV must pass the RIFF check.
  - If it doesn't and the source's copy does, the archived WAV is replaced: it isn't a complete copy, so it doesn't count as archived.
  - If the source is gone, the call is logged and given no row.
- **Cost of skipped calls:** a skipped call, such as an encrypted one, then costs a stat and two small reads at each start.

### The `pending_calls` table
- **Contents:** `json_path` (primary key), `start_time`, `old`, `ready` and `aside_run` (the transcriber run that set it aside), with an index on `(ready, old, start_time)`. It holds calls that are archived, or being archived, and not yet finished.
- **When a row goes:**
  - In the same transaction as `save_call()`.
  - When `process()` finds the call already done: `json_path` in `done`, or `save_call()` returning False, after which the row is deleted on its own.
  - When `process()` skips the call for something in its JSON: encrypted, no integer talkgroup, or not an object.
- **Rows are never deleted because a file is missing.** If the archived JSON or WAV can't be found, can't be parsed, or the WAV can't be read, the call is set aside for this run with a warning, and its row stays. An archive that answers but looks empty (a NAS disk not mounted, an empty bind directory) therefore can't wipe the queue.
- **Set aside for this run:** the row's `aside_run` is set to the run's id, and the main loop's query skips rows set aside by its own run, so a large number of them doesn't slow it down. Those warnings are capped at 20 an hour, then counted. A call that fails with any other error goes there too, so it is tried again at the next start, as now, and doesn't block the queue.
- **Without `--backfill`:** old rows stay untouched, so the table keeps growing while backfill stays off; the README says so.
- **Schema:** `create_all()` adds the table, so there is no migration.

*Alternative:* no table. The main loop would keep finding calls on the source and read them from the archive. A call archived and then pruned before it was transcribed would be lost at a restart, so the pruner would need two conditions: archived, and in `calls`. The single rule was preferred.

### Errors and outages
- **The archive test:** a stat of the archive's root, then writing and deleting a small probe file in it, one name per thread. The write catches a full or read-only archive, which a stat would miss.
- **Archive outage:** the test fails, or a write to the archive fails with `ENOSPC`, `EROFS` or `EDQUOT` (one that names a file elsewhere, such as the model cache, doesn't count). The thread that hit it puts the call back and pauses until the test succeeds, rechecking every 30 s. One message is logged when an outage starts, and one at the first successful copy or transcription after it: a full share can pass the small probe and fail the next copy, and that is still the same outage.
- **An error on one call while the test passes:**
  - In the archiver, the call is retried with backoff, from 1 minute up to 30 minutes, without blocking others. It is logged on the first failure and then once an hour, and at most 20 calls' errors are logged an hour (then a count), so a failing source doesn't log every call. This covers any exception while handling the call, including source errors such as `EIO` or `ESTALE` from NFS. (A JSON that doesn't parse, in any encoding, is treated like an incomplete WAV instead.)
  - In the main loop, the call is set aside for the run, as above.
- **A source file that has disappeared** is dropped by the archiver.
- **In `process()`:** with an archive, an `OSError` other than `FileNotFoundError` runs the archive test. That includes the WAV check, where `os.path.exists()`, which hides every error, is replaced by an `os.stat`. The test failing means an outage; passing means an error on this call.
- **Stopping:** every wait checks the stop flag at least once a second, so SIGTERM and Ctrl-C work during an outage.
- **CIFS behaviour:** mounts are `soft` by default, so calls fail with an error after a timeout instead of hanging.
- **Health file:** the main loop touches it, as now. An outage doesn't count as unhealthy.
- **Backlog warning:** with an archive, the `backlog` warning counts the ready new rows instead of `pending`.

### Startup order, `--once` and the old import
- **Order:** the `transcripts.jsonl` import runs first and still heartbeats. It keeps reading call JSONs from the source. Then every row is marked `old`, and the archiver starts.
- **`--once`:**
  - The archiver makes one full pass. It waits out new calls' WAVs and outages, but each call gets only one attempt at a per-call error; those are logged and left for the next run.
  - It then sets a "finished" flag.
  - The main loop exits once that flag is set and every ready row is done or set aside.
- **An empty `SCANNER_ARCHIVE_DIR`** means no archive, so the override's setting can be cleared for a one-off run.

## Risks / Trade-offs

- **[The share is down when a container starts]** → Docker can't mount the volume and doesn't start the container, and `unless-stopped` doesn't retry it. The web UI is then down, even though the database is local. The README says to run `docker compose up -d` again. The API keeps working without the override.
- **[Live transcripts pause during an outage]** → Nothing is lost, and there is one place to read from. This rests on an assumption the user hasn't confirmed.
- **[A long hang in the kernel stalls the main loop past the healthcheck's 120 s]** → The container shows as unhealthy, but Docker doesn't restart it for that.
- **[Removing the volume while the share is still mounted could delete files on it]** → Docker keeps a volume's options, and Compose offers to recreate a volume whose options changed, including after a password change. A task tests removal against a scratch folder on the share before the real volume is ever removed. The README says to `docker compose down` first and never to use `down -v`.
- **[A hand-made copy that was cut short looks archived, since only names are compared]** → The README says to let the transcriber do the copying.
- **[Two threads write to SQLite]** → WAL and the 30 s busy timeout already cover this; each thread uses its own session.
- **[The main loop polls `pending_calls`]** → One indexed query per `--interval` (1 s), which adds up to a second to a new call's transcription.
- **[A row whose files are gone for good stays and warns at every start]** → Rare (a deleted archived file with its original pruned). The README says how to delete such rows.
- **[The RIFF rule is checked only on 272 test set WAVs]** → Task 1.0 checks it on a sample of about 1,000 WAVs from the SDR machine before anything relies on it.
- **[The archive grows by about 1.8 GB a day]** → The share had about 23 TB free on 2026-12-17.

## Migration Plan

1. Confirm the outage behaviour (wait for the archive), which the user hasn't decided yet. Find out which database is the live one. If it is this machine's, `--backfill` will also transcribe about 112,000 calls, which is 4–5 days at 3–4 s each, with new calls first. Decide whether to keep `--backfill`.
2. Put the share's settings in `.env` on the transcriber's machine, `chmod 600 .env`, and add `compose.archive.yaml` to `COMPOSE_FILE`.
3. `docker compose up -d --build transcriber api`. The December recordings are copied in the background; until a call is copied, its audio returns 404.
4. Don't prune the SDR machine until the archiver has caught up.

Rollback: remove the override from `COMPOSE_FILE` and redeploy. The extra table is ignored. Recordings pruned meanwhile would have to be copied back from the archive.
