# Whisper transcriber (tacn_scanner.transcriber) and the transcript API (tacn_scanner.api). Built and run by
# compose.yaml as the `transcriber` and `api` services, with the repo's root as the build context.
#
# Ubuntu 24.04 with its own numpy and scipy packages, not python:slim with PyPI wheels, on purpose:
# that is the stack the test set results were measured on. The PyPI numpy wheel (OpenBLAS) rounds the
# mel features differently from Ubuntu's build (reference BLAS), which flips close beam-search choices
# and scored 12.3% WER against 10.7% on the same clips.
#
# Stages: `lock` turns uv.lock into each image's package list. `deps` is everything the CPU transcriber needs but its code, and `rocm-deps` adds AMD GPU support to
# it. `rocm` (built by compose.rocm.yaml) and `base` are those two plus the code, which comes last so that a
# code change doesn't repeat the downloads. `api` is the small API image (no Whisper). `base` is the last stage,
# so a plain build gives the CPU transcriber image.
#
# Each image gets only the modules its service uses, so a change to one service doesn't rebuild the other.

FROM ghcr.io/astral-sh/uv:0.12.19 AS uv


# Each image's packages, from uv.lock. The images copy only their own list, so a change to pyproject.toml or
# uv.lock that leaves the list as it was (ruff's settings, a dev package) doesn't repeat their downloads.
FROM ubuntu:24.04 AS lock
COPY --from=uv /uv /usr/local/bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /lock
COPY pyproject.toml uv.lock ./
RUN for group in api transcriber; do \
        uv export --locked --no-cache --only-group "$group" --no-header --no-annotate -o "$group.txt" || exit 1; \
    done


FROM ubuntu:24.04 AS deps
COPY --from=uv /uv /usr/local/bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates python3 python3-numpy python3-scipy \
    && rm -rf /var/lib/apt/lists/* \
    && uv venv --no-cache --python /usr/bin/python3 --system-site-packages /opt/venv

ENV PATH=/opt/venv/bin:$PATH \
    VIRTUAL_ENV=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    SCANNER_CONFIG_DIR=/config \
    SCANNER_DATA_DIR=/data \
    SCANNER_HEALTH_FILE=/tmp/transcriber.alive \
    HF_HOME=/models \
    HOME=/tmp

WORKDIR /app
# `uv pip sync` installs exactly the list and resolves nothing, so numpy isn't pulled in from PyPI.
COPY --from=lock /lock/transcriber.txt /opt/
RUN uv pip sync --no-cache --require-hashes /opt/transcriber.txt

# /data: trunk-recorder's run dir (media/ in, scanner.db out). /config: the repo's config/ (read-only).
# /models: Hugging Face cache, so the Whisper model is downloaded once.
VOLUME ["/data", "/models"]
USER 1000:1000

# The first start may spend minutes downloading the model; after that the loop beats every few seconds.
HEALTHCHECK --interval=30s --timeout=10s --start-period=15m --retries=3 \
    CMD ["python", "-m", "tacn_scanner.transcriber", "--healthcheck"]

ENTRYPOINT ["python", "-m", "tacn_scanner.transcriber"]


# AMD GPUs: CTranslate2's ROCm build in place of the PyPI one, plus the ROCm libraries it loads
# (about 6 GB). The host needs only the amdgpu kernel driver, not ROCm. With no usable GPU in the
# container, this image transcribes on the CPU like the base one.
FROM deps AS rocm-deps
# The wheels are built against ROCm 7.2; keep CT2_VERSION in step with pyproject.toml.
ARG ROCM_VERSION=7.2.4
ARG CT2_VERSION=4.8.5
ARG CT2_ROCM_SHA256=ff1a4d081c1f3c57ca7677152ae5f264735c3230a463868ded1fd39839f238e3
USER root
# hipblas and hiprand are what libctranslate2 links; rocrand is hiprand's undeclared dependency.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gpg unzip \
    && curl -fsSL https://repo.radeon.com/rocm/rocm.gpg.key | gpg --dearmor -o /etc/apt/keyrings/rocm.gpg \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/rocm.gpg] https://repo.radeon.com/rocm/apt/${ROCM_VERSION} noble main" \
        > /etc/apt/sources.list.d/rocm.list \
    && printf 'Package: *\nPin: release o=repo.radeon.com\nPin-Priority: 600\n' > /etc/apt/preferences.d/rocm \
    && apt-get update \
    && apt-get install -y --no-install-recommends hipblas hiprand rocrand \
    && rm -rf /var/lib/apt/lists/*
# The ROCm wheels are only on GitHub's release page, one zip for every Python version.
RUN curl -fsSL -o /tmp/ct2.zip \
        "https://github.com/OpenNMT/CTranslate2/releases/download/v${CT2_VERSION}/rocm-python-wheels-Linux.zip" \
    && echo "${CT2_ROCM_SHA256}  /tmp/ct2.zip" | sha256sum -c - \
    && unzip -j -d /tmp/ct2 /tmp/ct2.zip "*/ctranslate2-${CT2_VERSION}-cp312-cp312-*.whl" \
    && uv pip install --no-cache --no-deps --reinstall /tmp/ct2/*.whl \
    && rm -rf /tmp/ct2 /tmp/ct2.zip
ENV LD_LIBRARY_PATH=/opt/rocm-${ROCM_VERSION}/lib
USER 1000:1000


FROM rocm-deps AS rocm
COPY src/tacn_scanner/__init__.py src/tacn_scanner/settings.py src/tacn_scanner/calls.py ./tacn_scanner/
COPY src/tacn_scanner/db/ ./tacn_scanner/db/
COPY src/tacn_scanner/transcriber/ ./tacn_scanner/transcriber/


# The API and the web UI: reads the database the transcriber writes, and serves the calls' audio from /data/media.
FROM python:3.12-slim AS api
COPY --from=uv /uv /usr/local/bin/
ENV PATH=/opt/venv/bin:$PATH \
    VIRTUAL_ENV=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    SCANNER_CONFIG_DIR=/config \
    SCANNER_DATA_DIR=/data \
    HOME=/tmp
WORKDIR /app
COPY --from=lock /lock/api.txt /opt/
RUN uv venv --no-cache --python /usr/local/bin/python3 /opt/venv \
    && uv pip sync --no-cache --require-hashes /opt/api.txt
COPY src/tacn_scanner/__init__.py src/tacn_scanner/settings.py src/tacn_scanner/calls.py ./tacn_scanner/
COPY src/tacn_scanner/db/ ./tacn_scanner/db/
COPY src/tacn_scanner/api/ ./tacn_scanner/api/
VOLUME ["/data"]
USER 1000:1000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=5)"]
# Open live feeds (browsers on /api/ws, curl on /api/stream) never end on their own: give them 3 s on shutdown.
ENTRYPOINT ["uvicorn", "--factory", "tacn_scanner.api.app:create_app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "3"]


FROM deps AS base
COPY src/tacn_scanner/__init__.py src/tacn_scanner/settings.py src/tacn_scanner/calls.py ./tacn_scanner/
COPY src/tacn_scanner/db/ ./tacn_scanner/db/
COPY src/tacn_scanner/transcriber/ ./tacn_scanner/transcriber/
