# Tasks

## 1. Waiting calls in the database

- [x] 1.0 On a random sample of about 1,000 WAVs from the SDR machine's storage (`~/pi-media`), spread over several days and picked without listing the whole tree, count read-only how many have a RIFF size other than the file size minus 8; verify the count is zero, or revise the completeness check in design.md before going on
- [x] 1.1 Add the `pending_calls` model (`json_path`, `start_time`, `old`, `ready`, index on `(ready, old, start_time)`) to `db/models.py`; verify with a test that `make_engine()` adds the table to an existing database and leaves its rows alone
- [x] 1.2 Add store functions to add a row (none for a stored call or a duplicate), mark it ready, mark every row old, take the next ready new or old row in order skipping a given set, and remove a row, and make `save_call()` remove the row in its transaction; verify with tests for each, including a rolled-back save
- [x] 1.3 Move the call file name pattern from `db/import_jsonl.py` to a public helper in `calls.py`; verify the import tests still pass and a new test covers a name that doesn't match
- [x] 1.4 Describe the table in `README.md` (Database), including that it grows while backfill is off, and in `AGENTS.md`; verify the columns match the model

## 2. Archiver

- [x] 2.1 Write the single-call copy in `transcriber/archive.py` (parse the JSON, RIFF check, WAV via `.part`, row, JSON, then `ready`); verify with tests that a kill or failure at each step leaves no JSON in the archive or no ready row, that a retry succeeds, that a size change during the copy is caught, that a leftover `.part` is overwritten, that mtimes are carried over, and that the source is unchanged
- [x] 2.2 Write the `Archiver` loop (new calls first, old calls newest first, archive directories listed once, waits for WAVs that don't block others, the ten-minute rule for old calls, and the "finished" flag for `--once`); verify with tests, using an injected clock, for an already archived call, an archived but untracked one with a good WAV, a truncated WAV and its source present, and a truncated WAV with its source gone, one transcribed but not archived, an encrypted one, a bad JSON, a call in flight at startup, and an old call with a missing WAV
- [x] 2.3 Add error handling (the archive test with its write probe, outage pause with one message at each end, per-call backoff for any exception in a call, missing source files dropped, exit only for failures outside a call, waits that check the stop flag); verify with tests, using an injected clock, for an unreachable archive, a full one that passes a stat, one bad file among good ones, an `EIO` from the source, a JSON that isn't UTF-8, a source file that has disappeared, and SIGTERM during an outage
- [x] 2.4 Describe `archive.py` in `AGENTS.md`'s layout table

## 3. Main loop

- [x] 3.1 Add `--archive-dir` (default `$SCANNER_ARCHIVE_DIR`; empty or unset means none) and resolve stored paths against the archive when it is set; add the option to `make_args()` in `tests/test_transcriber_service.py` and verify the existing tests pass
- [x] 3.2 With an archive, mark rows old at startup and take ready calls from `pending_calls` (new first, old only with `--backfill`, skipping calls set aside, `--once` until the archiver has finished and nothing is left); verify with tests that a new call is transcribed ahead of a large backlog, that a call whose original was deleted is transcribed (also after a restart), that without `--backfill` old rows stay, that a row isn't taken before it is ready, with both threads running, and that `--once` neither exits before the archiver's pass ends nor waits forever on a failing call
- [x] 3.3 In `process()`, replace `os.path.exists()` with `os.stat`, delete the row only when the call is done or skipped for its JSON's content, set aside any other failure, and run the archive test on an `OSError`; verify with tests that an outage between reading the JSON and the WAV keeps the row, that missing or unreadable archived files keep it and don't block other rows, that an archive with every file missing deletes nothing, and that each kind of skipped call and an already stored call delete it
- [x] 3.4 Start the archiver after the old import, exit with status 1 if its thread dies unexpectedly, and stop it on SIGTERM; verify with tests that the import still heartbeats, that a dead thread ends the run with status 1, and that a stop during a copy exits cleanly
- [x] 3.5 Make the backlog warning count ready new rows when an archive is set; verify with a test
- [x] 3.6 Update the transcriber's `--help` text and its `AGENTS.md` entries; verify `python -m tacn_scanner.transcriber --help` shows the option

## 4. Compose and setup docs

- [x] 4.1 Write `compose.archive.yaml` and update the comments at the top of `compose.yaml`; verify with `docker compose -f … config -q` for every documented combination, with and without the override, that the API ends up with only the archive at `/data/media`, and that the base file parses without the variables
- [x] 4.2 Update `README.md`: the diagram, Two machines, the one-machine setup, the `.env` settings and `chmod 600`, changing the volume's options safely (never `down -v`), deleting a waiting row whose files are gone for good, outages and the container that doesn't start, which storage may be pruned, the "Nothing deletes old recordings" paragraph, and `evaluation label`'s use of `media/`; verify each `.env` example with `docker compose config`
- [x] 4.3 Update `AGENTS.md`'s Compose rows (the new file, and that the services no longer share only the run directory); verify they match `compose.archive.yaml`
- [x] 4.4 With a scratch local directory as the archive, verify that a container running as uid 1000 can write to the volume, and that removing and recreating the volume leaves the files in place

## 5. Integration checks

- [x] 5.1 Run `uv run pytest` and `uv run ruff check .`; verify both pass
- [x] 5.2 Run the transcriber image with `--once` on scratch source, archive and data directories holding a few calls from `testset/calls/`; verify the copies match the originals and the calls are in the scratch database
- [x] 5.3 Delete the scratch originals and run the API image on the scratch archive; verify a call's audio plays with a range request
- [x] 5.4 Once the user has put the share's credentials in `.env`, mount a scratch folder on the share as a test volume. Verify writing, renaming over an existing file, setting mtimes and reading back as uid 1000. Then remove the test volume, with the share both mounted and unmounted, and verify the folder's files survive. Remove the folder afterwards
- [x] 5.5 With the user's go-ahead, start the transcriber and API on the real storage; verify a new call is archived, transcribed and playable, and that `docker compose ps` shows both services healthy or running
