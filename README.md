# Chattanooga TACN Radio Scanner

A local radio scanner for Chattanooga Police Department and other Hamilton County public-safety traffic. It records calls from the Tennessee Advanced Communications Network (TACN), a P25 trunked radio system, with [trunk-recorder](https://github.com/TrunkRecorder/trunk-recorder), and transcribes each call with Whisper as soon as it ends.

Calls are recorded and transcribed as soon as they end. The transcripts go into a database, and a web page shows them as they arrive, with each transmission's audio a click away. An HTTP API serves the same data.

## How it works

```
SDRplay RSP1B on USB (the whole site in one 6 MHz window)
(or 2 × RTL-SDR, over rtl_tcp or USB, one per half of the site)
        │  IQ samples
        ▼
trunk-recorder  (container, robotastic/trunk-recorder:5.2.1, plus the SDRplay driver)
  • follows the control channel, records every whitelisted call inside its SDR windows
  • one WAV + one JSON per call → logs/trunk-recorder/media/
        │  files (the same directory, or over NFS from the SDR machine)
        ▼
transcriber  (container, built from docker/Dockerfile: src/tacn_scanner/transcriber/)
  • watches media/ for finished calls
  • with a media archive: copies each call there first, and works from that copy
  • faster-whisper large-v3 (on the CPU, or an AMD GPU), one pass per call, split back per transmission
  • → logs/trunk-recorder/scanner.db (SQLite) + its log
        │
        ▼
api  (container, src/tacn_scanner/api/: FastAPI)
  • web UI with live updates at http://127.0.0.1:8001
  • transcripts by talkgroup, agency, category, radio ID, text and time; each call's audio, from the
    media archive if there is one (docs at /docs)
```

Docker Compose (`compose.yaml`) runs the containers. They share nothing but files in the run directory (the calls in `media/`, and the database), so any of them can be stopped, restarted or rebuilt without touching the others. trunk-recorder can run on a different machine. With a [media archive](#media-archive), the transcriber and the API also share that.

The current setup uses two machines: a Raspberry Pi 4 with the RSP1B runs trunk-recorder and exports `media/` over NFS, and a desktop (Ryzen AI 9 HX 370) runs the transcriber on its integrated GPU. See [Two machines](#two-machines).

Each call is transcribed in one pass with word timestamps, then split back into its transmissions using the radio IDs in trunk-recorder's call JSON, so every transcript line says which radio spoke it.

## Requirements

- **An SDR that covers the site.** The site's channels span about 4.05 MHz. Either:
  - **An SDRplay RSP1B** on USB (what the scanner uses now). It covers all 16 channels at once. See [SDRplay RSP1B](#sdrplay-rsp1b).
  - **Two RTL-SDR dongles**, each served over the network with `rtl_tcp` (one per port) or plugged in (see [USB dongles](#usb-dongles)). One RTL-SDR can't see the whole site, so each covers half; one dongle alone works but covers only 7 of the 16 channels.
- **A machine for trunk-recorder**, next to the SDR. A Raspberry Pi 4 (2 GB) runs it with the RSP1B at 6 MS/s, but uses about 175% of its 400% CPU doing so and is close to its limit (see [SDRplay RSP1B](#sdrplay-rsp1b)). The trunk-recorder and SDRplay images build for arm64 and amd64.
- **A machine for the transcriber** with a reasonably fast CPU. Whisper large-v3 takes about 3–4 s per call on the CPU, however short the call is, and needs a few GB of RAM. It can run on an AMD GPU instead (see [GPU](#gpu)), and uses the CPU whenever there is no GPU it can use. This can be the same machine as trunk-recorder if that one is fast enough; a Pi isn't.
- **Docker with Compose v2** on both (`docker compose version` must work; the old `docker-compose` 1.x doesn't work with current Docker). Your user must be in the `docker` group.
- To measure transcription accuracy only: [uv](https://docs.astral.sh/uv/) and Ubuntu 24.04's Python 3.12 (see [Measuring transcription accuracy](#measuring-transcription-accuracy)), and for labelling clips an audio player (`paplay`, `pw-play`, `aplay` or `ffplay`).

## Setup

1. Set up the SDR in `config/scanner.conf` (see [Configuration](#configuration)): follow [SDRplay RSP1B](#sdrplay-rsp1b), or for RTL-SDRs set their `rtl_tcp` addresses or follow [USB dongles](#usb-dongles).
2. Create the directories the containers write to, so that they belong to you and not to root: `mkdir -p logs/trunk-recorder ~/.cache/huggingface`
3. If your user ID isn't 1000 (`id -u`), put `SCANNER_UID=…` and `SCANNER_GID=…` in a `.env` file next to `compose.yaml`. The containers run as that user.
4. Decide where the transcriber reads calls from: see [Two machines](#two-machines).

The Whisper model (about 3 GB) downloads on the transcriber's first start, into `~/.cache/huggingface`.

### Two machines

`compose.yaml` is set up for the two-machine layout: the transcriber's and the API's `media/` is the `trunk-recorder-media` volume, an NFS mount (read-only) of `/home/dan/tacn-scanner/logs/trunk-recorder/media` on 192.168.8.132. The database (`scanner.db`) stays in the local `logs/trunk-recorder/`, on the transcriber's machine; keep it on a local disk, as SQLite isn't safe on NFS.

- **On the SDR machine**, clone the repo, configure the SDR, and run trunk-recorder only: `docker compose up -d trunk-recorder`. Export its `logs/trunk-recorder/media` over NFS to the transcriber's network, e.g. in `/etc/exports`: `/home/dan/tacn-scanner/logs/trunk-recorder/media  192.168.8.0/24(ro,no_subtree_check)`, then `sudo exportfs -ra`.
- **On the transcriber machine**, change the address and path under `volumes: trunk-recorder-media:` at the end of `compose.yaml` to match, and run the transcriber and the API: `docker compose up -d --build transcriber api`. The host needs the NFS client (`sudo apt install nfs-common`). Don't start trunk-recorder there: its `scanner.conf` doesn't point at an SDR.

To keep the recordings on other storage than the SDR machine's, add a [media archive](#media-archive).

**On one machine**, delete the `trunk-recorder-media:/data/media:ro` lines from the transcriber's and the API's `volumes` and the `volumes:` block at the end of `compose.yaml`. Both containers then share the local `logs/trunk-recorder/`, and `docker compose up -d --build` starts everything.

### Media archive

The media archive keeps the permanent copy of every recording on storage you choose: an SMB share (the current setup: `Scanner` on the NAS at 192.168.8.96), NFS, or a directory. trunk-recorder's `media/` then only needs to hold calls until they have been copied.

- **Copying:** the transcriber copies each finished call there (its WAV, then its JSON, at the same path as in `media/`) before transcribing it, and transcribes it from the copy. It only ever reads `media/`. New calls are copied first, then calls that were already in `media/` when it started, newest first, whether or not they have been transcribed.
- **Playback:** the API serves recordings from the archive. A call that hasn't been copied yet has no audio in the web UI until it is.
- **Pruning `media/`:** a call can be deleted from `media/` once its JSON is in the archive: the WAV is always complete by then, and calls waiting to be transcribed are queued in the database (`pending_calls`), so they are transcribed after a restart even if `media/` no longer has them. Calls that are never archived (no complete WAV, or a JSON that isn't a call) are logged at each start of the transcriber and stay in `media/`.
- **Outages:** while the archive can't be reached or written to (full, read-only), copying and transcription wait for it, with one log line when that starts and one when it ends, and then carry on: no call is lost, but live transcripts pause. If the archive can't be mounted when the transcriber or the API starts, Docker doesn't start the container, and doesn't try again on its own: run `docker compose up -d transcriber api` once it is back. The web UI is down meanwhile.

To set it up, on the transcriber's machine:

1. Put the archive's settings in `.env` next to `compose.yaml`, and `chmod 600 .env` (it holds the share's password). `.env.example` has them with comments: `cp .env.example .env` if you have no `.env` yet, else copy its media archive section into yours.

   ```bash
   MEDIA_ARCHIVE_TYPE=cifs
   MEDIA_ARCHIVE_DEVICE=//192.168.8.96/Scanner
   MEDIA_ARCHIVE_OPTS='username=scanner,password=secret,uid=1000,gid=1000,vers=3.0'
   ```

   `uid` and `gid` must be the containers' user (`SCANNER_UID`/`SCANNER_GID`, 1000 by default). Use the NAS's IP address: Docker may not resolve `.local` names. Docker mounts the share itself, without `mount.cifs`, so `credentials=FILE` doesn't work, and the password can't contain a comma or a `'`; keep the single quotes if it contains `$` or `#`. The password shows in `docker volume inspect` and `docker compose config`. For NFS: `MEDIA_ARCHIVE_TYPE=nfs`, `MEDIA_ARCHIVE_DEVICE=:/export/path`, `MEDIA_ARCHIVE_OPTS=addr=…,nfsvers=4.2`. For a directory on this machine: `MEDIA_ARCHIVE_TYPE=none`, `MEDIA_ARCHIVE_DEVICE=/path/to/dir` (it must exist and be writable by the containers' user), `MEDIA_ARCHIVE_OPTS=bind`.
2. Add `compose.archive.yaml` to `COMPOSE_FILE` in `.env`, e.g. `COMPOSE_FILE=compose.yaml:compose.rocm.yaml:compose.archive.yaml`.
3. `docker compose up -d --build transcriber api`. The transcriber's log says how many calls it found in `media/` to check; copying them runs alongside transcription.

The transcriber's `--backfill` decides whether calls from before a start are transcribed. Without it, those already queued stay in `pending_calls`, which then keeps growing until a start with `--backfill`.

**Changing the settings.** Docker keeps a volume's settings from when it was created, and `docker compose up` offers to recreate a volume whose settings changed (a new password, say). Do it yourself instead, with the containers stopped, so the share isn't mounted while the volume is removed: `docker compose rm -sf transcriber api`, then `docker volume rm tacn-scanner_media-archive`, then `docker compose up -d transcriber api`. Removing the volume doesn't touch the files on the share once it is unmounted. **Never run `docker compose down -v`**: it removes volumes, and removing one that is still mounted could delete the files on it.

**Copies made by hand.** The transcriber treats a call as archived when the archive has its JSON and WAV, and only checks that WAV when the call isn't in the database yet. Let it do the copying rather than copying `media/` into the archive yourself; a copy cut short would look archived.

**A call whose files are gone for good.** A call queued in `pending_calls` whose files are missing from the archive is logged ("leaving … for the next start") and kept, in case the archive comes back. If it never will, delete its row: `sqlite3 logs/trunk-recorder/scanner.db "delete from pending_calls where json_path = 'tacn/…json'"`.

To transcribe calls that were put into the archive by hand (not through the transcriber), run the transcriber once on the archive itself (mounted at `/archive` in its container), without the archive setting: `docker compose run --rm -e SCANNER_ARCHIVE_DIR= transcriber --once --media-dir /archive`. It only reads the archive, and stores the same relative paths.

## Running

On two machines, run `docker compose up -d trunk-recorder` on the SDR machine and `docker compose up -d --build transcriber api` on the other; the commands below otherwise apply to whichever machine runs the service.

```bash
docker compose up -d --build            # start everything (and rebuild the transcriber after a code change)
docker compose logs -f transcriber      # follow the transcripts
docker compose ps                       # state and health of the containers
docker compose down                     # stop everything

docker compose up -d trunk-recorder     # record only
docker compose stop transcriber         # stop transcribing, keep recording
docker compose restart api              # the web UI and API alone (the transcriber doesn't need them)
docker compose restart trunk-recorder   # after editing a talkgroup list or the SDR settings
docker compose logs trunk-recorder-config   # which site channels each SDR window covers
docker compose run --rm transcriber --once  # transcribe every untranscribed call, then exit
```

Both containers restart on their own after a crash or a reboot, until you stop them. Stopping the transcriber lets the call in progress finish first.

The transcriber's log shows the transcripts, plus its warnings and errors. Each line is colored by talkgroup. The talkgroups share a 24-color palette in `whitelist.tsv` order, so the 25th talkgroup onward repeats a color.

The transcriber remembers which calls it has finished (they are in the database), so restarting never transcribes a call twice. When it starts it first catches up on calls recorded while it was down, oldest first; new calls go ahead of that backlog. To skip the catch-up, remove `--backfill` from the transcriber's `command` in `compose.yaml`. `docker compose run --rm transcriber --help` lists its other options.

### Output

Everything goes under `logs/trunk-recorder/`:

| File | What |
|---|---|
| `scanner.db` | The transcript database (SQLite, with its `-wal` and `-shm` files). See [Database](#database) |
| `media/` | Each call's WAV and JSON from trunk-recorder (on the SDR machine, when there are two). With a [media archive](#media-archive), only until they have been copied there |
| `transcripts.txt`, `transcripts.jsonl` | Written by versions before the database, and no longer. The transcriber imports `transcripts.jsonl` when it starts, until the import has finished once (see [Upgrading from transcripts.jsonl](#upgrading-from-transcriptsjsonl)). After that they can be deleted |
| `scanner.db.pre-autoincrement` | A copy of the database from before a one-time schema upgrade (ids that are never reused), made the first time the new transcriber or API opens a database created earlier. It can be deleted once things work |
| `transcripts.jsonl.imported` | Marks that import as done. Delete it to import again (calls already in the database are skipped) |

The containers' own output is in Docker's logs (`docker compose logs trunk-recorder` or `transcriber`), capped at 100 MB per container. `backlog` warnings from the transcriber mean Whisper can't keep up.

Nothing deletes old recordings or transcripts: `media/` (or the media archive) and the database grow until you clear them. Deleting a recording keeps its transcript, but the API can no longer serve its audio. With a [media archive](#media-archive), a call can be deleted from `media/` once its JSON is in the archive; deleting it from the archive loses its audio.

Encrypted calls are not recorded or transcribed.

### Database

`scanner.db` has four tables:

| Table | One row per | Holds |
|---|---|---|
| `talkgroups` | talkgroup | `tgid`, `name`, `agency`, `category` (`law`, `fire`, `ems`, `interop`), from `config/talkgroups.tsv` (reloaded when that file changes). A talkgroup heard but not listed there gets a row named by trunk-recorder's tag, with no agency or category |
| `calls` | transcribed call | talkgroup, `start_time`/`stop_time`, `duration`, frequency, `emergency`, the joined `text`, the Whisper `model`, the `device` it ran on and how long it took (`proc_s`), the recording's `audio_path` and `json_path` (relative to `media/`), and trunk-recorder's whole call JSON (`meta`) |
| `transmissions` | transmission (one radio keying up) | `call_id`, `idx` within the call, `rid` (radio ID), `offset` (seconds into the call's recording) and `duration`, `start_time`, frequency, `error_count`, `text`, and `words`: each word with Whisper's probability for it (0–1). On the test set 1.7% of words at 0.95 or above were wrong and 26% of those below 0.5, so a low value is a hint, not proof of an error |
| `pending_calls` | call in the [media archive](#media-archive) not yet transcribed | `json_path` (relative to the archive), `start_time`, `old` (there before the transcriber's last start: transcribed only with `--backfill`), `ready` (its JSON and WAV are both in the archive) and `aside_run` (set when a run left it for the next start). Only used with an archive. Without `--backfill` its old rows are never transcribed, so it keeps growing until a start with `--backfill` |

Times are Unix seconds. A call with no speech is stored too, with empty text, so that it isn't transcribed again.

To query it directly: `sqlite3 logs/trunk-recorder/scanner.db`. To use another database (e.g. PostgreSQL), set `SCANNER_DB_URL` to an SQLAlchemy URL in `config/scanner.conf`; this needs its Python driver added to the `api` group in `pyproject.toml` (`uv add --group api …`), and only SQLite has been tested.

### Web UI

http://127.0.0.1:8001 shows the newest 100 transmissions and adds new ones as the transcriber finishes them (within about a second); as each arrives, the oldest moves off the page. Each line has the time, the talkgroup (colored), its category, the radio ID and the text.

- **Listen live** (the bar under the header, which stays at the top): ▶ plays new transmissions as they arrive, one after another, and ■ stops. Its own filters (category, agency, talkgroups, radio ID) choose what plays, independently of the list: e.g. play only fire and EMS while the list shows everything. The browser remembers them. While listening, the bar shows what is playing, how many are queued (beyond 20 the oldest are skipped), a skip button and the volume.
- **Show** filters the list by category, agency, talkgroups (the picker groups them by agency), text, or radio ID. Clicking a talkgroup name or a radio ID filters to it. The filters are kept in the address, so a filtered view can be bookmarked.
- **▶** on a line plays that transmission: the call's recording from the transmission's offset to its end. Click again to stop. While listening live, the queue carries on afterwards.
- **Confidence** underlines words Whisper was unsure of: red below 50%, grey below 80%. Hover a word for its probability.
- **Pause** stops adding lines while you read; a button shows how many arrived meanwhile.
- **Older →** at the bottom pages back through history, 100 at a time, and **← Newer** returns. A page of history stays still: new transmissions are counted in a button that goes back to the latest. Changing a filter also goes back to the latest, except after opening a call from a search (next).
- **Opening a call from a search:** while the list is searched by text or radio ID, clicking a line shows the history at its call. The call is at the top, with the line you clicked highlighted and older traffic below. The search is cleared; category, agency and talkgroups stay, and changing them keeps the place in time (click a talkgroup name to follow only that channel). **← Newer** shows what followed the call and ends at the live page; **Latest** goes there directly. The browser's Back returns to the search results. The address names the call, so it can be bookmarked, and the time on each search result is a link to it, e.g. for a new tab.
- Transmissions of the same call are drawn together.

The page gets updates over a WebSocket. If the connection drops, it reconnects on its own and catches up on what it missed. A call that the transcriber stores late (the backlog after a restart) appears in its place in time order, not at the top.

### API

The `api` service also serves the web UI and the database at http://127.0.0.1:8001, by default to this machine only. To reach it from other machines, put `API_ADDR=0.0.0.0` in `.env` (and `API_PORT=…` for another port), then `docker compose up -d api`. It has no authentication, so open it only to a network you trust. (`/robots.txt` asks crawlers to stay out, but that stops nobody.) Interactive documentation, where every endpoint can be tried, is at http://127.0.0.1:8001/docs.

| Endpoint | What |
|---|---|
| `GET /api/transmissions` | Transmissions with text, newest first, each with its talkgroup, agency, category, radio ID, time, and offset into the call's audio. `empty=true` includes those with no text, `words=true` adds word probabilities |
| `GET /api/calls` | Calls, newest first. `transmissions=true` includes each call's transmissions; `emergency=true` only emergency calls |
| `GET /api/calls/{id}` | One call with its transmissions and word probabilities; `meta=true` adds trunk-recorder's call JSON |
| `GET /api/calls/{id}/audio` | The call's WAV. Supports range requests, so a player can seek to a transmission's `offset` |
| `GET /api/talkgroups` | Talkgroups with their agency and category; filter with `category` and `agency` |
| `WS /api/ws` | The live feed over a WebSocket, which the web UI uses. Connections from pages on other sites are refused (browsers send their `Origin`); clients that aren't browsers aren't affected. Send `{"type": "subscribe", "id": 1, "category": ["fire"], "after": 1234}` (also `tgid`, `agency`, `rid`, `q`), and again to change the filters. It sends `{"type": "transmission", "sub": 1, "data": {…}}` per new transmission (an `/api/transmissions` item with words), `ready` once transmissions after `after` have been replayed (its `last_id` is where to resume, even when it is lower than `after`), `position` (the id to resume after) when idle, and `gap` if `after` is too far back to replay or the database was replaced (reload the list). A message it can't accept gets `{"type": "error"}` |
| `GET /api/stream` | The same feed as [Server-Sent Events](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events): `event: transmission` with one `/api/transmissions` item (with words) as `data`. Takes the same `tgid`, `category`, `agency`, `rid` and `q` filters. A reconnecting client resumes after its `Last-Event-ID`; `event: gap` means it missed too much to replay, or the database was replaced, and should reload |
| `GET /api/health` | `{"status": "ok", "latest_transcription": …}` when the database answers. `latest_transcription` is null when none of the newest 20,000 calls was transcribed here (e.g. right after importing `transcripts.jsonl`) |

The two list endpoints filter with `tgid`, `category`, `agency`, `rid` (radio ID), `q` (text contains, case-insensitive), `since` and `until` (ISO 8601 or Unix seconds), and take `order` (`desc` or `asc`), `limit` (up to 1000, default 100) and `offset`. `q` takes up to 200 characters and a repeated parameter up to 500 values; beyond that the API answers 422. Repeat a parameter to match any of its values. Each response has `items` and `next_offset`, which is `null` on the last page. Times in responses are ISO 8601 in the host's timezone, and each item's `ts` is the same time in Unix seconds. To page back through results that keep growing, pass the last item's `ts` and `id` as `before_time` and `before_id` (newest-first order only) instead of `offset`: unlike `until`, that never skips items with the same time. To page towards the present, pass the last item's `ts` and `id` as `after_time` and `after_id`, with `order=asc` (oldest first). `/api/transmissions` also returns `last_id`, the newest transmission id when the page was read; subscribing to the live feed with `after` set to it misses nothing in between. Examples:

```bash
curl 'http://127.0.0.1:8001/api/transmissions?category=fire&category=ems&limit=20'
curl 'http://127.0.0.1:8001/api/transmissions?tgid=1027&tgid=1029&tgid=1051&since=2026-12-11T08:00'
curl 'http://127.0.0.1:8001/api/calls?agency=Hamilton%20County%20Sheriff&q=pursuit&transmissions=true'
curl -o call.wav 'http://127.0.0.1:8001/api/calls/1234/audio'
curl -N 'http://127.0.0.1:8001/api/stream?category=law'     # follow new law-enforcement transmissions
```

Most queries take tens of milliseconds on 400,000 transmissions; `q` reads every transmission's text and takes about a second.

### Upgrading from transcripts.jsonl

Before the database, the transcriber wrote `transcripts.jsonl` and `transcripts.txt`. When it starts, it imports `logs/trunk-recorder/transcripts.jsonl` before anything else, so that `--backfill` doesn't transcribe every recorded call again. If the import is stopped or fails partway, the next start carries on where it left off; once it has finished, it writes `transcripts.jsonl.imported` and doesn't import again. It reads each call's JSON from `media/` where it is still there; otherwise the call's start comes from its file name and each transmission's offset from the old whole-second times, which are up to a second early. The import of 185,000 calls takes about a minute without the call JSONs and longer over NFS with them. Its progress is in `docker compose logs transcriber`.

To run the import by hand instead (it skips calls already in the database): `docker compose run --rm --entrypoint python transcriber -m tacn_scanner.db import-jsonl`.

## Configuration

| File | What |
|---|---|
| `config/scanner.conf` | Your settings, as plain `KEY=value` lines: the SDRs (`SDR_HOST`/`SDR_PORT` or a full `SDR_ARGS`, `SDR_GAINS`, `SDR_PPM`, and the `SDR2_*` equivalents), `WHISPER_MODEL` and `WHISPER_DEVICE` (see [GPU](#gpu)), and optionally `SCANNER_DB_URL` (see [Database](#database)). Leave `SDR2_PORT` empty to run on the first dongle alone. Apply a change with `docker compose up -d`. |
| `config/whitelist.tsv` | The talkgroups to record, one ID per line; `#` starts a comment. Read at startup, so run `docker compose restart trunk-recorder` after editing. |
| `config/talkgroups.tsv` | `tgid<TAB>name<TAB>agency<TAB>category`. Display names for talkgroups, and the agency and category (`law`, `fire`, `ems`, `interop`) that the API filters on; may list more than the whitelist. The transcriber reloads it into the database when it changes. |
| `config/trunk-recorder.json` | trunk-recorder's config template: the SDR window centers, sample rates and recorder counts. Don't set device, gain or ppm here; they are filled in from `scanner.conf`. |
| `config/prompts.json` | Optional per-talkgroup Whisper prompts (`{"default": "...", "groups": [{"name": ..., "tgids": [...], "prompt": "..."}]}`). Not present by default: per-agency prompts tested worse than the built-in one. |
| `compose.yaml` | The containers, and the NFS volume the transcriber and API read calls from (see [Two machines](#two-machines)). `TR_IMAGE` (environment or `.env`) picks another trunk-recorder image; `API_ADDR` and `API_PORT` where the API listens. |
| `compose.usb.yaml` | Adds USB passthrough to trunk-recorder, for [USB dongles](#usb-dongles). |
| `compose.sdrplay.yaml` | Builds and runs trunk-recorder with SDRplay support (`docker/Dockerfile.sdrplay`), for an [SDRplay RSP1B](#sdrplay-rsp1b). |
| `compose.rocm.yaml` | Builds and runs the transcriber with AMD GPU support, for Whisper on the [GPU](#gpu). |

**To record more or fewer talkgroups**, edit `config/whitelist.tsv`, name any new ones in `config/talkgroups.tsv` (with their agency and category), and run `docker compose restart trunk-recorder`.

**SDR windows.** An SDRplay RSP has one source centered on 856.4125 MHz that takes in the whole site, with 10 recorders (`SDRPLAY_RECORDERS` in `src/tacn_scanner/recorder/render_config.py`; the most seen in use at once so far is 8). With RTL-SDRs, the first SDR (`SDR_*`, port 1234) is centered on 855.3125 MHz and covers 854.3875–856.2375, including the primary control channel. The second (`SDR2_*`, port 1235) is centered on 857.6 MHz and covers 856.7625–858.4375. trunk-recorder records only channels inside these windows. Each source's `digitalRecorders` is how many calls it can record at once: 4 and 6, 10 in total, for windows that hold 7 and 9 site channels. A call that starts while every recorder on its source is busy is not recorded.

### USB dongles

A dongle plugged into this machine is used directly, without `rtl_tcp`. The two SDRs are set separately, so one can be USB and the other remote.

1. Install the RTL-SDR udev rules on the host, so that the dongles belong to the `plugdev` group and the kernel's DVB-T driver leaves them alone. On Debian and Ubuntu: `sudo apt install rtl-sdr`, then replug the dongles. `ls -l /dev/bus/usb/*/` should show them as `root plugdev`.
2. In `config/scanner.conf`, set the device strings:

   ```
   SDR_ARGS=rtl=0
   SDR2_ARGS=rtl=1
   ```

   The number is the device index, in the order `rtl_test` lists the dongles. That order can change when they are replugged, which would swap the two windows. To pin them, use serial numbers (`SDR_ARGS=rtl=00000101`). Most dongles ship with the same serial, `00000001`; give each its own with `rtl_eeprom -d 0 -s 00000101` and replug it.
3. Add `compose.usb.yaml`, which passes the USB devices into the trunk-recorder container. Put this in `.env` next to `compose.yaml`:

   ```
   COMPOSE_FILE=compose.yaml:compose.usb.yaml
   ```

   Every `docker compose` command then includes it. Without `.env`, pass `-f compose.yaml -f compose.usb.yaml` each time.
4. `docker compose up -d`, then check `docker compose logs trunk-recorder`.

If trunk-recorder can't open a dongle:

- `usb_open error -3`: the container may not write to the device. Check step 1. If your host's group for SDRs isn't gid 46 (`getent group plugdev`), set `SDR_USB_GID=…` in `.env`.
- `usb_claim_interface error -6`: the kernel's DVB-T driver holds the dongle. `sudo rmmod dvb_usb_rtl28xxu`, and blacklist it to make that permanent (`echo blacklist dvb_usb_rtl28xxu | sudo tee /etc/modprobe.d/blacklist-rtl.conf`).
- Only one program can use a dongle at a time: stop `rtl_tcp`, `rtl_test` and other SDR software first.

Gain and ppm work as they do over `rtl_tcp`. This has been tested as far as the container reaching the host's USB devices, not with a dongle attached: the dongles here are remote.

### SDRplay RSP1B

This is what the scanner runs on now, on a Raspberry Pi 4. One RSP1B replaces both RTL-SDRs: it samples 6 MHz at once, centered on 856.4125 MHz, which takes in all 16 site channels. The other RSP models should work the same way but haven't been considered in detail.

The stock trunk-recorder image has no SDRplay driver, so `compose.sdrplay.yaml` builds one that does. The build downloads SDRplay's proprietary API (3.15.2) from sdrplay.com; by building the image you accept [SDRplay's license](https://www.sdrplay.com/api). Nothing from SDRplay has to be installed on the host. If the SDRplay API is installed there anyway, stop its service (`sudo systemctl disable --now sdrplay`), because only one service can hold the RSP.

1. Let your SDR group use the RSP. Without this, only root can open it:

   ```bash
   echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="1df7", MODE="0660", GROUP="plugdev"' | sudo tee /etc/udev/rules.d/66-sdrplay.rules
   sudo udevadm control --reload
   ```

   Then replug the RSP. `lsusb -d 1df7:` shows its bus and device number, and `ls -l /dev/bus/usb/BUS/DEVICE` should show `root plugdev`.
2. In `config/scanner.conf`:

   ```
   SDR_ARGS=soapy=0,driver=sdrplay
   SDR_GAINS=RFGR:3,IFGR:40
   SDR_PPM=0
   SDR2_PORT=
   SDR2_ARGS=
   ```

   With more than one RSP attached, pick one by serial number: `SDR_ARGS=soapy=0,driver=sdrplay,serial=…`. Further `key=value` pairs in the string are passed to the driver as settings, e.g. `,biasT_ctrl=true` for the bias tee.
3. Add both USB override files. Put this in `.env` next to `compose.yaml`:

   ```
   COMPOSE_FILE=compose.yaml:compose.usb.yaml:compose.sdrplay.yaml
   ```

4. `docker compose up -d --build`, then check `docker compose logs trunk-recorder-config` (it should report 16/16 site channels from one SDR) and `docker compose logs trunk-recorder`.

**Gain.** An RSP has two stages, and both numbers are gain *reductions*: a higher number means less gain. `RFGR` is the LNA state, 0 (most gain) to 9 (least). `IFGR` is the IF reduction in dB, 20 to 59. `RFGR:3,IFGR:40` is only a starting point. If the control channel decodes badly, try more gain (lower numbers) first; if calls get worse when the site is busy, the front end is overloading, so raise `RFGR`. The RSP's AGC stays off.

**Frequency correction.** The RSP1B's oscillator is good to 0.5 ppm, so start with `SDR_PPM=0` (the −4 in `scanner.conf` belongs to the RTL-SDRs). Fractions of a ppm are accepted.

If trunk-recorder logs `no available RSP devices found`, the RSP isn't plugged in, step 1 hasn't taken effect (replug it), or another program or SDRplay service has it. Restart trunk-recorder after replugging the RSP.

**Known behaviour on the Pi 4:**

- After the RSP is plugged in or powered up, trunk-recorder exits once while the RSP loads its firmware, and the restart policy brings it back. That is expected.
- At 6 MS/s trunk-recorder uses about 175% CPU, close to what a Pi 4 can do. Once (2026-12-05) it started dropping samples (overflows, `O` in its log), the control channel decode rate fell to zero, and it kept cycling control channels without exiting or recording. Restarting the container then failed with `sdrplay_api_ServiceNotResponding`, and only unplugging and replugging the RSP fixed it. If calls stop appearing in `media/`, check `docker compose logs trunk-recorder` for this.

### GPU

The transcriber picks where Whisper runs when it starts (`WHISPER_DEVICE` in `config/scanner.conf`):

| `WHISPER_DEVICE` | What happens |
|---|---|
| `auto` (default) | The GPU if there is one and a test transcription works on it, otherwise the CPU. If the GPU fails on a call later and the CPU can transcribe that call, the transcriber moves to the CPU and carries on. |
| `cpu` | Always the CPU. |
| `gpu` | The GPU, and the transcriber fails to start without one. |

Its log says which it chose: `whisper ready (GPU)`, or `GPU not used (…); falling back to the CPU`.

The standard image has no GPU support, so it always ends up on the CPU. For an **AMD GPU** (ROCm: Radeon RX 6000 series and later, and recent Ryzen integrated graphics), add `compose.rocm.yaml`:

1. Check that the host has the `amdgpu` kernel driver's compute device: `ls /dev/kfd`. ROCm itself doesn't need to be installed on the host; it is in the image.
2. Check which groups own the GPU's device nodes: `stat -c '%g %n' /dev/kfd /dev/dri/*`. If they aren't 992 (`render`) and 44 (`video`), put `GPU_RENDER_GID=…` and `GPU_VIDEO_GID=…` in `.env`.
3. Put this in `.env` next to `compose.yaml` (add it to the list if `COMPOSE_FILE` is already there):

   ```
   COMPOSE_FILE=compose.yaml:compose.rocm.yaml
   ```

4. `docker compose up -d --build`. The first build downloads about 2 GB of ROCm libraries, and the image is 8.5 GB against 0.7 GB.

**Whether it is worth it depends on the GPU.** Measured on a Ryzen AI 9 HX 370 with its integrated Radeon 890M (2026-11-18, 272 calls, large-v3):

| Whisper on | Time per call | WER |
|---|---|---|
| CPU, standard image (int8, 12 threads) | 4.4 s | 10.0% |
| Radeon 890M (float16) | 3.6 s | 11.7% |
| Radeon 890M (float32) | 12 s | 11.7% |
| CPU, ROCm image (the fallback) | 4.6 s | 11.5% |

So on this integrated GPU, Whisper is about 18% faster and leaves the CPU free, but gets 1.7 points more words wrong. A discrete GPU should be much faster; none has been tried. Note the last row: the ROCm image's CPU fallback is also a little slower and less accurate than the standard image, so use `compose.rocm.yaml` only on a machine where the GPU is the point.

NVIDIA GPUs aren't set up: the code would use one, but the image has no CUDA libraries.

### Tuning reception

These notes are for the RTL-SDRs.

- trunk-recorder logs `Requested Gain of 40.2 not supported, driver using: 0`. It's harmless: gr-osmosdr's rtl_tcp driver always reports 0, but the gain is applied. (USB dongles report the real gain.)
- Uncorrected, both dongles read low by about 3.3 and 3.7 kHz (−3.9 and −4.3 ppm), so `SDR_PPM` and `SDR2_PPM` are −4. RTL-SDRs take whole ppm only, and trunk-recorder's `autoTune` corrects the remainder. If it starts warning that the AutoTune offset exceeds 3.5 ppm, take the `AutoTune:` values from `docker compose logs trunk-recorder` and add Hz ÷ center MHz to the ppm. The sign matters: the wrong sign doubles the error and the control channel barely decodes.

For any SDR:

- Each call JSON's `freq_error` and `freqList[].error_count` show tuning and decode quality.
- Every talkgroup gets the default priority 1, so it can always be recorded as long as a recorder is free.

## Measuring transcription accuracy

`tacn_scanner.evaluation` builds a hand-labelled test set and measures Whisper's word error rate (WER) on it. It runs on the host from a virtual environment with the same packages as the transcriber image. That includes Ubuntu 24.04's own numpy and scipy (`sudo apt install python3-numpy python3-scipy`), which the environment picks up through `--system-site-packages`; other builds of numpy give measurably different transcripts:

```bash
uv venv --system-site-packages    # once; creates .venv/
uv sync                           # the packages in uv.lock, and this project's own

uv run python -m tacn_scanner.evaluation label --add 50    # sample 50 transmissions from the database, play each and type the correct text (from media/: see below)
uv run python -m tacn_scanner.evaluation score --drafts    # WER of the live transcripts (no Whisper run)
uv run python -m tacn_scanner.evaluation score             # re-transcribe the labelled clips with current settings
uv run python -m tacn_scanner.evaluation score --set vad_filter=False --name no-vad   # try a faster-whisper option
uv run python -m tacn_scanner.evaluation compare           # every saved run side by side, against the current labels
```

Don't skip `uv venv`: the `.venv/` that `uv sync` or `uv run` creates on its own can't see Ubuntu's numpy and scipy, and uv is told never to install them from PyPI. If you get `No module named 'numpy'`, or have moved the checkout, run both commands again (`uv venv --clear --system-site-packages`).

The `brotli>=1.2` in `pyproject.toml` matters on systems whose packaged brotli is 1.1: the old version crashes Hugging Face model downloads with `process() takes no keyword arguments`.

Labels and the sampled calls live in `testset/`, so the set survives clearing `logs/`. `label --add` copies each sampled call from `logs/trunk-recorder/media/` (`--tr-dir` for another run directory), so it can only sample calls still there; with a [media archive](#media-archive), point `--tr-dir` at a directory whose `media/` is the archive (e.g. a symlink to where the share is mounted) to sample older ones. Scoring ignores case, punctuation and number formatting ("10-8" = "ten eight").

Results so far (2026-11-08, 187 clips, large-v3, on the CPU; [GPU](#gpu) has the GPU's numbers):

- Current settings: **10.7% WER**. Most errors are in transmissions under 2 s (25%), against 12% at 2–5 s and 6% above.
- Transcribing whole calls beats one transmission at a time: 10.7% vs 17.0%.
- The built-in prompt of local vocabulary is worth 6 points (17.1% without it). Per-agency prompts, adding recent lines as context, and changing the VAD settings all made it worse.
- Since then the set has grown to 277 speech clips; large-v3 on the CPU scores **10.0%** on all of them (2026-11-18).

Other speech-to-text models, on the same 187 clips in call mode, all did worse than large-v3's 10.7%:

| Model | WER |
|---|---|
| Whisper medium | 22.0% |
| Cohere Transcribe 2.0 | 20.2% |
| NVIDIA Parakeet TDT 0.6B v2 | 25.0% |
| NVIDIA Parakeet TDT 0.6B v3 | 27.3% |

CrisperWhisper was also tried and was worse on radio numbers and unit IDs. large-v3-turbo falls into repetition loops.

## Development

The code has a test suite and a lint configuration; neither needs Docker, the SDRs or the Whisper model. With the environment from [Measuring transcription accuracy](#measuring-transcription-accuracy):

```bash
uv run pytest          # a few seconds
uv run ruff check .
```

Dependencies are in `pyproject.toml`, in one group per image (`api`, `transcriber`) plus `dev` for the host, and `uv.lock` pins everything they pull in. After editing them, run `uv lock` (or use `uv add --group …`, which does it) and commit both files; the image build fails if they disagree.

The tests don't measure transcription accuracy; `tacn_scanner.evaluation` does. The code is the `tacn_scanner` package:

| Path | What |
|---|---|
| `src/tacn_scanner/transcriber/` | The `transcriber` service: finds new calls, runs Whisper, stores the transcripts |
| `src/tacn_scanner/api/` | The `api` service and the web UI (`static/`) |
| `src/tacn_scanner/db/` | The database both of them use |
| `src/tacn_scanner/recorder/` | Renders trunk-recorder's configuration |
| `src/tacn_scanner/evaluation/` | The test set tool |
| `tests/` | The test suite |
| `docker/` | The images |

Each command is run as a module and has `--help`, e.g. `uv run python -m tacn_scanner.transcriber --help`. `AGENTS.md` has the details for changing the code.

## Radio system

- **System:** TACN, P25 Phase II capable. WACN `BEE00`, SysID `2A5`. [RadioReference](https://www.radioreference.com/db/sid/6355) sid 6355.
- **Site:** Chattanooga Simulcast, RFSS 2, site 10 ("Site 2.10"), NAC `2A0`.
- **Control channels:** 855.2125 primary; alternates 856.2375, 856.7625 and 857.2375.
- **Site channels (16):** 854.3875, 854.9125, 855.1875, 855.2125c, 855.9875, 856.0875, 856.2375c, 856.7625c, 856.9625, 857.2375c, 857.4375, 857.4875, 857.7125, 857.9375, 858.2375, 858.4375 ("c" = control channel; the alternates likely carry voice when not active).
- **CPD voice:** Phase I FDMA, in the clear.

### Recorded talkgroups

Talkgroup IDs come from RadioReference and have been seen live on the site.

| Agency | Talkgroups |
|---|---|
| Chattanooga PD | 1027, 1029, 1051 Adam, Baker and Charlie dispatch · 1031 Info · 1035 Car-to-Car · 1041 Special Ops · 1043 City Net 2 · 1049 City Net 1 · 1053 Detectives · 1055 SWAT 1 · 1569, 1571, 1573 Tac 1–3 |
| Hamilton County Sheriff | 1223, 1225 Dispatch East and West · 1491 Info · 1323 Talk · 1227 CID · 1229 Narcotics · 2061 Narcotics/Special Ops · 1233, 1493 SWAT 1 and 2 · 1235 Fugitive · 1237 Civil · 1281 Park Rangers · 1395 Court Security · 1325 Jail Ops |
| CHA Airport | 1137 Police Dispatch · 1141 Police Tac · 1139 Fire Dispatch · 1143 Fire Tac |
| Fire and EMS | 1061 Chattanooga Fire Dispatch · 1241 Hamilton County Fire Dispatch Main · 1165 Hamilton County EMS Main |
| Other police | 1191 East Ridge PD Main · 1367 Soddy-Daisy PD Main · 1401 UTC Police Dispatch |
| Erlanger Life Force (medevac) | 1389 Dispatch · 1391 Med Net |

County "HC Law" (1125) and Sheriff SRO (1127) are encrypted.
