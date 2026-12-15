# Proposal

## Why

The code is five flat scripts of up to 674 lines. `tr_transcriber.py` mixes Whisper, text cleanup, prompts, file discovery, console output, the service loop and the CLI; `scanner_db.py` and `tr_transcriber.py` depend on each other through a hidden import; and names such as `testset.py` (next to `tests/` and `testset/`) don't say what a file does. A conventional package with one job per module makes the code easier to find, test and change.

## What Changes

- Move the Python code into a `src/tacn_scanner/` package with subpackages `db`, `transcriber`, `api`, `recorder` and `evaluation`, plus shared `settings.py` and `calls.py`.
- Split the large scripts along their existing seams, and remove the import cycle between the database and the transcriber.
- Replace `api.py`'s import-time globals with a `create_app()` factory that owns the engine, media directory and live feed. This is the one deliberate design change.
- Move `web/` into the API package as its static files, contents unchanged.
- Move the Dockerfiles and the SDRplay entrypoint to `docker/`, and copy code into the images after the dependencies, so a code edit no longer repeats the 2 GB ROCm download. Each image gets only the modules its service needs.
- Rename the test files to match the modules they cover.
- Update `README.md` and `AGENTS.md` for the new paths and commands.
- **BREAKING** (developer commands): the root scripts go away, with no wrappers:

| Before | After |
|---|---|
| `python tr_transcriber.py …` | `python -m tacn_scanner.transcriber …` |
| `python scanner_db.py …` | `python -m tacn_scanner.db …` |
| `python render_config.py` | `python -m tacn_scanner.recorder.render_config` |
| `python testset.py …` | `python -m tacn_scanner.evaluation …` |
| `uvicorn api:app …` | `uvicorn --factory tacn_scanner.api.app:create_app …` |

Subcommands and options stay the same.

Not included: type hints, `pathlib`, replacing `print` with `logging`, changes to `app.js`, and removal of `testset/*.bak`. The first three are a possible follow-up.

## Capabilities

### New Capabilities

None. This is a refactor with no change to system behavior, so the change sets `skip_specs: true`.

### Modified Capabilities

None. The project has no specs yet.

## Impact

- **Code:** every Python file, every test file, `pyproject.toml` and `.gitignore`.
- **Deployment:** `compose.yaml`, `compose.rocm.yaml`, `compose.sdrplay.yaml`, both Dockerfiles and `.dockerignore`. The images built from this repo need a rebuild; the first ROCm rebuild downloads its 2 GB once more. The transcriber machine and the SDR machine (the Raspberry Pi) share only `media/`, so they can be updated separately.
- **Unchanged:** the HTTP and WebSocket API, database schema, environment variables, `config/`, `testset/`, `logs/`, Compose filenames, service, container and image names, and pinned runtime dependencies.
