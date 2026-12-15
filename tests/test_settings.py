"""settings.py: the checkout's directories by default, the environment's when set."""
import os
import subprocess
import sys

import pytest
from conftest import ROOT


@pytest.mark.parametrize(("env", "config", "data"), [
    ({}, os.path.join(ROOT, "config"), os.path.join(ROOT, "logs", "trunk-recorder")),
    ({"SCANNER_CONFIG_DIR": "", "SCANNER_DATA_DIR": ""}, os.path.join(ROOT, "config"),
     os.path.join(ROOT, "logs", "trunk-recorder")),                                      # empty counts as unset
    ({"SCANNER_CONFIG_DIR": "/config", "SCANNER_DATA_DIR": "/data"}, "/config", "/data"),
])
def test_paths(env, config, data):
    """In a subprocess: the module reads the environment at import, and conftest has set it here."""
    out = subprocess.run(
        [sys.executable, "-c", "from tacn_scanner import settings as s; print(s.ROOT, s.CONFIG_DIR, s.DATA_DIR, sep='\\n')"],
        env={"PYTHONPATH": os.path.join(ROOT, "src"), **env}, cwd="/", capture_output=True, text=True, check=True).stdout
    assert out.splitlines() == [ROOT, config, data]
