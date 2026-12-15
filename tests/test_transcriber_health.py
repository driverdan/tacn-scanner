"""transcriber/health.py: the container healthcheck, directly and through the command line."""
import os
import time

import pytest

from tacn_scanner.transcriber import cli
from tacn_scanner.transcriber.health import HEALTH_MAX_AGE, healthcheck


def test_healthcheck(tmp_path):
    f = tmp_path / "alive"
    assert healthcheck(str(f)) == 1
    assert healthcheck(None) == 1
    f.touch()
    assert healthcheck(str(f)) == 0
    old = time.time() - HEALTH_MAX_AGE - 5
    os.utime(f, (old, old))
    assert healthcheck(str(f)) == 1


def test_healthcheck_command_line(tmp_path, monkeypatch):
    f = tmp_path / "alive"
    f.touch()
    monkeypatch.setattr("sys.argv", ["tacn_scanner.transcriber", "--healthcheck", "--health-file", str(f)])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
