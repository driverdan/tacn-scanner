"""Shared setup for the test suite.

The environment is set here, at import time, before any test module imports the project: settings.py
reads SCANNER_DATA_DIR and SCANNER_CONFIG_DIR when it is imported, create_app() and make_engine() take their
defaults from SCANNER_DB_URL and SCANNER_MEDIA_DIR, and the Transcriber imports
$SCANNER_DATA_DIR/transcripts.jsonl when it starts. Left at their defaults they would point at the
real logs/trunk-recorder/ (its 750 MB database) and config/. Everything points into a scratch
directory instead, removed when the session ends; tests that need a database make their own in tmp_path.
"""
import os
import shutil
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRATCH = tempfile.mkdtemp(prefix="scanner-tests-")
CONFIG_DIR = os.path.join(SCRATCH, "config")
DATA_DIR = os.path.join(SCRATCH, "data")
os.makedirs(os.path.join(DATA_DIR, "media"))
os.makedirs(CONFIG_DIR)
os.environ.update(
    SCANNER_CONFIG_DIR=CONFIG_DIR,
    SCANNER_DATA_DIR=DATA_DIR,
    SCANNER_DB_URL="sqlite:///" + os.path.join(DATA_DIR, "scanner.db"),
    SCANNER_MEDIA_DIR=os.path.join(DATA_DIR, "media"),
)
for var in ("SCANNER_HEALTH_FILE", "WHISPER_MODEL", "WHISPER_DEVICE", "NO_COLOR"):
    os.environ.pop(var, None)

# A fixed talkgroups.tsv, so nothing depends on the real config/.
TALKGROUPS_TSV = """\
# tgid\tname\tagency\tcategory
1027\tHC CPD A (Adam Dispatch)\tChattanooga PD\tlaw
1061\tCFD Dispatch\tChattanooga Fire\tFIRE
1165\tHC EMS Main\tHamilton County EMS\tems
1401\tUTC Police
"""
with open(os.path.join(CONFIG_DIR, "talkgroups.tsv"), "w") as _f:
    _f.write(TALKGROUPS_TSV)

import pytest

from tacn_scanner import settings
from tacn_scanner.db.engine import make_engine
from tacn_scanner.db.models import Call, Talkgroup, Transmission
from tacn_scanner.db.store import save_call

# The modules really took the scratch paths (a test that ran with the real ones could write to logs/).
assert settings.DATA_DIR == DATA_DIR and settings.CONFIG_DIR == CONFIG_DIR, "SCANNER_* not set before import"

TESTSET_CALLS = os.path.join(ROOT, "testset", "calls")
# A real call from the test set: 3.96 s, three transmissions (radios 2010012, 2020790, 2010012).
CALL_45 = "1027-1794173976.881_857712500.0-call_45"


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(SCRATCH, ignore_errors=True)


@pytest.fixture
def db_url(tmp_path):
    return "sqlite:///" + str(tmp_path / "scanner.db")


@pytest.fixture
def engine(db_url):
    eng = make_engine(db_url)
    yield eng
    eng.dispose()


def add_talkgroups(engine, rows):
    """rows: [(tgid, name, agency, category)]"""
    from sqlalchemy.orm import Session
    with Session(engine) as s, s.begin():
        for tgid, name, agency, category in rows:
            s.merge(Talkgroup(tgid=tgid, name=name, agency=agency, category=category))


def count(engine, model):
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(model))


_call_seq = [0]


def add_call(engine, tgid, start, txs, json_path=None, audio_path=None, transcribed_at=None, emergency=False,
             tag="", meta=None):
    """Store a call through save_call(). txs: [(offset, rid, text)] or [(offset, rid, text, words)];
    every transmission starts at `start` + offset. Returns the call id."""
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    _call_seq[0] += 1
    json_path = json_path or f"tacn/2026/12/11/{tgid}-{start}-call_{_call_seq[0]}.json"
    rows = []
    for i, tx in enumerate(txs):
        offset, rid, text = tx[:3]
        words = tx[3] if len(tx) > 3 else [[w, 0.9] for w in text.split()]
        rows.append(Transmission(idx=i, tgid=tgid, start_time=start + offset, offset=offset, duration=1.0,
                                            rid=rid, freq=851000000, error_count=0, text=text, words=words))
    call = Call(json_path=json_path, audio_path=audio_path or json_path[:-5] + ".wav", system="tacn",
                           tgid=tgid, talkgroup_tag=tag, start_time=start, stop_time=start + 5, duration=5.0,
                           freq=851000000, emergency=emergency, text=" ".join(t[2] for t in txs if t[2]),
                           model="large-v3", device="cpu", proc_s=1.0, transcribed_at=transcribed_at, meta=meta)
    assert save_call(engine, call, rows)
    with Session(engine) as s:
        return s.scalar(select(Call.id).where(Call.json_path == json_path))
