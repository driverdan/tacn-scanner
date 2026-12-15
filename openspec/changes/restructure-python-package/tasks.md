# Tasks

Unless a task says otherwise, "suite passes" means `./venv/bin/python -m pytest` and `./venv/bin/ruff check .` both succeed. Each group updates the `AGENTS.md` and `README.md` passages about the files it moves. Scratch output goes outside the repo, and manual runs set `SCANNER_DATA_DIR`, `SCANNER_DB_URL` and `SCANNER_MEDIA_DIR` to scratch paths.

## 1. Baseline

- [x] 1.1 Create a branch from `main` and verify the suite passes with 223 tests
- [x] 1.2 Save the current app's OpenAPI document to scratch, with the `SCANNER_*` paths set before importing `api`; verify it lists every `/api` HTTP route and the real `scanner.db` wasn't opened
- [x] 1.3 Save the `--help` output of each script and subcommand, and the files `render_config.py` renders into a scratch run directory; verify each saved file is non-empty
- [x] 1.4 Copy `testset/` to scratch and save the output of `score --drafts` and `compare` on the copy; verify both report WER figures
- [x] 1.5 Run `testset.py --dir <copy> score --device cpu --name before` from the venv; verify a per-clip results file exists in the copy and `testset/results/` is untouched
- [x] 1.6 Tag the current `scanner-transcriber`, `scanner-transcriber-rocm` and `scanner-api` images `pre-restructure`, and save `pip freeze` from each; verify the tags and saved lists exist

## 2. Package skeleton

- [x] 2.1 Add `src/tacn_scanner/` with empty `__init__.py` files, the build configuration, pytest `pythonpath` and ruff first-party settings in `pyproject.toml`, and `*.egg-info/` in `.gitignore`; verify `./venv/bin/python -m pip install --no-deps -e .` works, `pip freeze` shows no other package changed, `git status` shows no egg-info, and the suite passes
- [x] 2.2 Add `settings.py` and have the existing scripts take their paths from it; verify the path defaults and environment overrides with a test, and that the suite passes
- [x] 2.3 Document the editable install in `README.md`, including repeating it after moving the checkout, change `./venv/bin/pip` to `./venv/bin/python -m pip` in both docs, and describe the layout and import rules in `AGENTS.md`; verify the documented install command runs as written

## 3. Calls and database

- [x] 3.1 Move the call JSON helpers to `calls.py`, with their tests in `test_calls.py`; verify the suite passes and `calls.py` imports only the standard library
- [x] 3.2 Split `scanner_db.py` into `db/`, import `calls` at the top of `import_jsonl.py`, and rename the tests to match; verify the suite passes and no database module imports the transcriber
- [x] 3.3 Add `db/cli.py` and `db/__main__.py`, and delete `scanner_db.py`; verify both commands work against a scratch database, and `--help` differs from 1.3 only in command and file names
- [x] 3.4 Update the database passages and the manual import command in the docs; verify no reference to `scanner_db.py` remains in them

## 4. Transcriber

- [x] 4.1 Move text, prompts, audio, console and Whisper code to their modules, with their tests; verify the suite passes
- [x] 4.2 Move `CallScanner` and the WAV checks to `discovery.py`, the healthcheck to `health.py` and `Transcriber` to `service.py`; point test patches at the modules that use the names, and verify each moved patch takes effect and the suite passes
- [x] 4.3 Add `transcriber/cli.py` and `transcriber/__main__.py`, and delete `tr_transcriber.py`; verify `--help` differs from 1.3 only in command and file names, `--healthcheck` works, and a `--once --device cpu` run on a few copied calls stores them in a scratch database
- [x] 4.4 Update the transcriber passages in the docs; verify no reference to `tr_transcriber.py` remains in them

## 5. API

- [x] 5.1 Move schemas, filters and the feed to their modules, passing the engine to `Feed` and the feed to `follow()`, and add a test that `audio_url()` matches the audio route; verify the suite passes with patches on the new modules
- [x] 5.2 Move the endpoints to `routes.py` and `live.py` and add `create_app()`; build test apps through it, give the SSE tests' requests an app, and verify the suite passes
- [x] 5.3 Move `web/` to `api/static/` without changing its contents and delete `api.py`; verify `/` and its assets are served and that `/openapi.json` equals the document saved in 1.2
- [x] 5.4 Add a subprocess test that importing `api.app` succeeds with numpy, scipy, CTranslate2 and faster-whisper blocked, and opens no database; verify it passes
- [x] 5.5 Run the API with uvicorn on a scratch database and check the UI in a browser: list, filters, history pages, a live transmission and audio playback; verify there are no console errors
- [x] 5.6 Update the API and web UI passages in the docs, using `./venv/bin/python -m uvicorn`; verify the documented command runs as written

## 6. Recorder configuration and evaluation

- [x] 6.1 Move `render_config.py` to `recorder/`, using `settings.py`; add a subprocess test that it imports with third-party packages blocked, and verify it renders the files saved in 1.3 byte for byte
- [x] 6.2 Split `testset.py` into `evaluation/` with module-level imports, rename its tests and delete the script; verify the suite passes, `score --drafts` and `compare` on the scratch copy match 1.4, and `--help` differs from 1.3 only in command and file names
- [x] 6.3 Add a test that `sample()` adds clips to a scratch test set from a scratch database and calls in `testset/calls/`; verify it passes
- [x] 6.4 Update the rendering and accuracy-measurement passages in the docs; verify the documented `compare` command runs as written and no old script remains at the repo root

## 7. Docker and Compose

- [x] 7.1 Move the Dockerfiles and SDRplay entrypoint to `docker/`, restructure the stages and copy per-image modules as in `design.md`, and update `.dockerignore` and the Compose files' Dockerfile paths; verify `docker compose … config -q` for every documented combination
- [x] 7.2 Write a scratch override file that gives every built image a temporary tag, and build the CPU, `rocm`, `api` and SDRplay images through `docker compose build`; verify they build, the live tags still point to the same image IDs, and the SDRplay entrypoint is present and executable
- [x] 7.3 List the package files in the transcriber and API images; verify they match the table in `design.md`, with no `evaluation/` in either
- [x] 7.4 Mount the package for `trunk-recorder-config` and run its stock container against a scratch run directory; verify it exits 0 and its output matches 1.3
- [x] 7.5 Temporarily edit one file under `transcriber/`, one under `api/` and one under `evaluation/` in turn, rebuilding after each; verify the ROCm download layers come from the cache, the `api/` edit leaves the transcriber image IDs unchanged, the `transcriber/` edit leaves the API image ID unchanged, and the `evaluation/` edit changes neither, then revert the edits
- [x] 7.6 Update the Docker passages in the docs, and the in-image test set command with its `evaluation/` mount; verify the documented paths and targets exist

## 8. Integration checks

All image runs use the temporary tags from 7.2.

- [x] 8.1 Verify in the CPU transcriber image that numpy loads from `/usr/lib/python3/dist-packages`, and that each image's `pip freeze` matches the list saved in 1.6 (accepted differences in the transcriber images: newer `filelock`, `flatbuffers` and `PyYAML`, which aren't pinned, and `websockets`, pinned after the old images were built; the old code built on the same day gets the same packages)
- [x] 8.2 Run the test set in the CPU image on the scratch copy, with `evaluation/` mounted and the same options as 1.5; verify every clip's hypothesis matches the baseline. If any differ, run the old code in the `pre-restructure` CPU image to tell an environment difference from a regression
- [x] 8.3 Run the CPU transcriber image in watch mode on a few copied calls in scratch; verify the calls are stored, `docker inspect` reports `healthy`, and `docker stop` ends it with exit status 0
- [x] 8.4 With no other transcriber running, repeat 8.3 with the ROCm image and the GPU; verify the log says Whisper runs on the GPU
- [x] 8.5 Run the API image on that database until its healthcheck reports `healthy`; verify it serves the transcripts, the audio and the web UI
- [x] 8.6 Search the repo, apart from `openspec/`, for old filenames and commands; verify only intentional historical mentions remain, and the suite passes
- [x] 8.7 Remove the containers and temporary image tags made for these checks; verify the `pre-restructure` and live tags remain

## Workflow follow-up

- Merge the branch after review.
- Roll out to each machine with its own command from the design's Migration Plan. This restarts live services, so the user decides when.
- Remove the `pre-restructure` image tags once the rollout has proved itself.
- Archive the change.
