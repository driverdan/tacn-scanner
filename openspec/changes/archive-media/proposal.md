# Proposal

## Why

Recordings live only where trunk-recorder writes them, on the SDR machine, and that storage will be pruned. The transcriber and the API need a permanent copy on network storage that doesn't depend on the SDR machine keeping its files.

## What Changes

- **New `media-archive` volume:** an optional Compose override, `compose.archive.yaml`, adds it. It holds the permanent copy of every recording. Its type, location and mount options come from environment variables in `.env`, so it can be an SMB share (the current one is `Scanner` on `busstation.local`), NFS, or a local directory.
- **`trunk-recorder-media` becomes temporary storage:** with the override, the transcriber only reads it, to find new calls and copy them.
- **Copy, then transcribe:** the transcriber copies each finished call (WAV and JSON) to the archive and transcribes it from there. Archived calls waiting to be transcribed are queued in the database.
  - Copying runs independently of transcription, so a transcription backlog doesn't delay it.
  - New calls go first, for both copying and transcription.
- **Existing recordings:** calls already on `trunk-recorder-media` are copied too, whether or not they have been transcribed.
- **Restarts:** because the queue is in the database, a call archived but not yet transcribed is still transcribed after a restart, even if the original has been pruned.
- **Archive outages:** while the archive is unreachable, copying and transcription wait, then carry on when it returns. (An assumption: transcribing from the original meanwhile was offered and not chosen either way.)
- **API:** with the override, it serves recordings from `media-archive`. **BREAKING** for a deployment that adds the override: audio not yet copied to the archive can't be played until it is. Also, the web UI no longer starts while the archive is unreachable.
- **Without the override:** nothing changes, on either machine.

Out of scope: pruning `trunk-recorder-media`, finding recordings missing from past days, deleting anything from the archive, and pointing `evaluation`'s clip sampling at the archive.

## Capabilities

### New Capabilities
- `media-archive`: keeping a permanent copy of every recording, and transcribing and serving recordings from it.

### Modified Capabilities

None.

## Impact

- **Compose:** a new `compose.archive.yaml`. `.env` gets the share's settings, including its password, and adds the override to `COMPOSE_FILE`. `compose.yaml` changes only in its comments.
- **Transcriber:** a new archiver module and option, and changes to the main loop, in `src/tacn_scanner/transcriber/`.
- **Database:** a new table in `src/tacn_scanner/db/` for archived calls waiting to be transcribed. No existing table changes.
- **API:** no code change.
- **Evaluation:** `evaluation label --add` samples clips from `<tr-dir>/media`. Once the SDR machine is pruned, older calls are only in the archive, which the host doesn't mount.
- **Docs and tests:** `README.md`, `AGENTS.md` and the tests. No new dependencies.
