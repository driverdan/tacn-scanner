# Design

## Context

See `proposal.md` for the motivation. These constraints shape the approach:

- `render_config.py` runs in a stock `python:3.12-slim` container with nothing installed.
- The API image has no numpy, scipy or Whisper.
- numpy and scipy must be Ubuntu 24.04's builds. PyPI's numpy raised WER from 10.7% to 12.3%.
- Settings are read from the environment at import, and `tests/conftest.py` depends on that.
- The tests monkeypatch module globals (`api.engine`, `api.feed`, `tt.load_model`, the feed's constants). After a split, a patch on the wrong module can silently do nothing.
- The Dockerfile's `rocm` stage builds on the stage that contains the code, so any code edit invalidates its 2 GB download.
- Baseline on 2026-12-15: 223 tests pass and ruff is clean.

## Goals / Non-Goals

**Goals:**

- One job per module, with dependencies pointing one way.
- Each step leaves the tests and lint passing, so a regression is easy to place.
- An edit to one service's code doesn't rebuild or restart the other.
- Evidence that behavior is unchanged: the same API schema and the same per-clip transcripts.

**Non-Goals:**

- Publishing to PyPI or installing a wheel in the images.
- Rewriting function bodies beyond what moving them requires.
- Compatibility wrappers for the old scripts.

## Decisions

### Package layout

```
src/tacn_scanner/
  __init__.py            empty, as are the subpackages'
  settings.py            ROOT, CONFIG_DIR, DATA_DIR
  calls.py               load_call, transmissions, call_start_time, call_stop_time, wav_of
  db/
    models.py            Base, Talkgroup, Call, Transmission
    engine.py            default_url, make_engine, migrate_autoincrement
    talkgroups.py        read/sync/ensure talkgroups, TalkgroupSync, TALKGROUPS_FILE
    store.py             done_calls, save_call, transcript_records
    import_jsonl.py      import_jsonl and its helpers
    cli.py               import-jsonl and talkgroups commands
    __main__.py          calls cli.main()
  transcriber/
    cli.py               options and signal handling
    __main__.py          calls cli.main()
    service.py           Transcriber, PENDING_TIMEOUT
    health.py            healthcheck, HEALTH_MAX_AGE
    discovery.py         CallScanner, wav_settled, mtime_of
    audio.py             read_wav
    whisper.py           load_model, transcribe, GPU checks, alignment guard
    text.py              clean_text, tx_words, words_text, split_words, HALLUCINATIONS
    prompts.py           DEFAULT_PROMPT, PROMPTS_FILE, Prompts
    console.py           log, TalkgroupColors, use_color
  api/
    app.py               create_app, lifespan, static mount
    dependencies.py      DB session dependency
    schemas.py           response models, tx_out, call_out, iso
    filters.py           Filters, StreamFilters, where_talkgroup, epoch, input limits
    feed.py              Subscriber, Feed, follow, feed constants
    routes.py            health, talkgroups, transmissions, calls and audio; HEALTH_SCAN
    live.py              /api/stream and /api/ws; sse, Subscribe
    static/              index.html, app.js, style.css
  recorder/
    render_config.py
  evaluation/
    cli.py               label, score and compare commands
    __main__.py          calls cli.main()
    dataset.py           JSONL and WAV files, CallAudio, sampling, context
    labeling.py          Player, label
    scoring.py           normalize, align, run_whisper, evaluate, compare, score
docker/
  Dockerfile  Dockerfile.sdrplay  sdrplay-entrypoint.sh
```

The name `tacn_scanner` matches the repo; plain `scanner` is too generic. `src/` stops code from importing by accident of the working directory. `Filters` and `StreamFilters` share a file because they must be kept in step.

Dependencies point one way:

```
settings <-- calls <-- db <-- api
   ^           ^        ^
   |           +--------+---- transcriber <-- evaluation
   +-- recorder
```

`calls.py` is what breaks the cycle: the importer needs only `load_call()` and `transmissions()`, which don't use numpy.

### Import-light boundaries are tested

`__init__.py` files stay empty and callers import from the defining module. Re-exports would be shorter to use, but could pull SQLAlchemy into `render_config` or numpy into the API. Subprocess tests import `recorder.render_config` with third-party packages blocked, and `api.app` with numpy, scipy, CTranslate2 and faster-whisper blocked.

### `create_app()` owns the API's state

`create_app(engine=None, media_dir=None)` builds the app and puts the engine, media directory and a `Feed(engine)` on `app.state`. It does so itself, not in the lifespan, because most API tests never run the lifespan. Routes read them from the request or WebSocket's app. `follow()` takes the feed as an argument. Nothing opens the database at import.

- *Alternative: keep globals in a `state.py`.* A smaller diff, but tests would still patch globals, and any `from state import engine` would keep the unpatched object.
- The feed's constants stay module globals in `feed.py`, and tests patch them there.
- `audio_url()` builds `/api/calls/{id}/audio` directly. It uses `app.url_path_for()` today, but the feed builds items with no request or app to hand. A test checks it against the route.
- The static files are mounted last, so the API routes keep precedence.

### Install only in the host venv

`pyproject.toml` gains a setuptools build and minimal project metadata. The host venv uses `./venv/bin/python -m pip install --no-deps -e .`. Pytest gets `pythonpath = ["src"]`, so tests run without the install.

The install creates `src/tacn_scanner.egg-info/`, which `.gitignore` must cover, and records the checkout's absolute path, so it has to be repeated if the checkout moves. The venv's own `pip`, `pytest` and `uvicorn` scripts are already broken by such a move, so the docs use the `./venv/bin/python -m …` form for all of them.

The project declares no runtime dependencies; a comment points to the `requirements*.txt` files, which stay authoritative. Declaring them would duplicate the pins and could pull in PyPI's numpy.

Images copy their modules to `/app/tacn_scanner` (see Docker stages) and set `PYTHONPATH=/app`. The config renderer bind-mounts the package to the same path. Installing a wheel instead would add a build step and not help the renderer.

### Repo root

`settings.ROOT` comes from the location of `settings.py`, two directories above the package. It supplies defaults only in a checkout; containers set `SCANNER_CONFIG_DIR` and `SCANNER_DATA_DIR`. `evaluation` defaults `--dir` to `ROOT/testset`, so running it in a container needs an explicit `--dir`.

### Docker stages

```
deps (Ubuntu + pip packages + ENV, HEALTHCHECK, ENTRYPOINT)
  +-- rocm-deps (ROCm libraries + wheel) -- rocm (+ code)
  +-- base (+ code) ............ final stage, default target
api (python:3.12-slim + API packages, then code)
```

Each image copies only what its service uses, as today:

| Image | Modules |
|---|---|
| transcriber (`base`, `rocm`) | `__init__.py`, `settings.py`, `calls.py`, `db/`, `transcriber/` |
| `api` | `__init__.py`, `settings.py`, `calls.py`, `db/`, `api/` |

Copying the whole package would be simpler, but an `app.js` edit would then change the transcriber image, and the next `up -d --build` would restart it and reload Whisper.

`evaluation/` is in no image. Test set runs inside the transcriber image bind-mount it, as they mount `testset.py` today, so editing it doesn't change the image:

```bash
docker run --rm --entrypoint python \
  -v "$PWD/src/tacn_scanner/evaluation:/app/tacn_scanner/evaluation:ro" \
  -v "$PWD/testset:/testset" -v "$HOME/.cache/huggingface:/models" \
  scanner-transcriber -m tacn_scanner.evaluation --dir /testset score --name NAME
```

The targets `rocm` and `api` keep their names, and a build without a target is still the CPU transcriber. Compose files stay at the root so existing `COMPOSE_FILE` values in `.env` keep working. `.dockerignore` stays an allowlist: the modules in the table, the requirements files and the SDRplay entrypoint, without `__pycache__`.

Images are built with `docker compose build`, since this host has no buildx and the classic builder builds every stage. During development a scratch override file gives the images temporary tags, so the tags that the live services use don't change until rollout.

### CLI names

`main()` lives in each part's `cli.py`, which gives tests a normal import target; `__main__.py` only calls it, behind an `if __name__ == "__main__"` guard. Each `ArgumentParser` sets `prog` to its `python -m …` form, because the default under `-m` is `__main__.py`.

The parsers use `description=__doc__`, so each script's docstring moves to its `cli.py`, with old script names updated. Otherwise `--help` would lose its description.

### Tests

Tests stay in one flat directory, renamed after the modules they cover. Most change only imports, patch targets and app construction, and what they assert stays the same. Before relying on a moved monkeypatch, confirm that the test fails without it. These need more:

- `Feed.fetch()` and `Feed.max_id()` become instance methods, so the batching test's `staticmethod` patch has to change.
- The SSE tests call `stream()` with a bare `Request`; it now needs an `app` in its scope.
- Tests that call `main()` import it from `transcriber/cli.py`.

`testset.py` imports project modules inside functions, where neither the tests nor ruff would notice a wrong path. `evaluation/` imports them at module level instead, which is safe because it always runs with numpy. A new test covers `sample()`, which nothing exercises today.

## Risks / Trade-offs

- [A monkeypatch lands on a module that no longer uses the name, and the test passes for the wrong reason] → Patch where the name is looked up, and check that each moved patch takes effect.
- [The API changes subtly] → Save `/openapi.json` before the refactor and require the same document afterwards. WebSocket behavior is covered by the feed tests.
- [An image copies too few modules and fails at start] → Run every built image on scratch data before rollout.
- [Transcription changes subtly] → Compare per-clip hypotheses with a fresh baseline, not just WER, which can hide differences that cancel out.
- [A test or check touches the real `logs/` or `testset/results/`] → Keep conftest's path assertion, set the `SCANNER_*` paths to scratch for manual runs (importing today's `api.py` opens the default database), and use scratch copies.
- [Intermediate commits don't build images] → Work on a branch and merge it whole.
- [`git blame` is harder to follow across splits] → Use `git mv` for the largest remaining part, and keep moves free of unrelated edits.

## Migration Plan

The two machines share only `media/` over NFS, whose layout doesn't change, so they can be updated in either order and at different times.

1. Merge the branch once every check passes.
2. On the transcriber machine, pull and run `docker compose up -d --build transcriber api`. Don't start trunk-recorder there. Calls recorded meanwhile are transcribed afterwards.
3. On the SDR machine, when a short gap in recording is acceptable, pull and run `docker compose up -d trunk-recorder`, which also runs the config renderer. Don't run a bare `docker compose up` there: it would start the transcriber and API next to the recorder. The SDRplay image's contents don't change, so it needs no rebuild.
4. Check `docker compose ps`, the logs, the newest calls and the web UI.

The existing `.env`, `config/` and `logs/` carry over.

To roll back, check out the previous commit and repeat the same per-machine command. On the transcriber machine, the images tagged `pre-restructure` can be retagged first, then started without `--build`. The database schema doesn't change, so no data migration is needed either way.
