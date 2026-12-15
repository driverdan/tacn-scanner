"""What the containers can import: each image has only its service's packages and modules (docker/Dockerfile),
and the config renderer runs in a stock Python image. In subprocesses, with everything else blocked."""
import os
import subprocess
import sys

import pytest
from conftest import ROOT

BLOCKER = """
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if BLOCKED(name):
            raise ModuleNotFoundError(f"blocked: {name}", name=name)
sys.meta_path.insert(0, Block())
def outside(*parts):
    # Is this one of the project's modules that the image lacks? `parts`: what docker/Dockerfile copies into it.
    have = {"tacn_scanner", *(f"tacn_scanner.{p}" for p in parts)}
    return lambda name: name.split(".")[0] == "tacn_scanner" and ".".join(name.split(".")[:2]) not in have
"""


def run(code, env):
    r = subprocess.run([sys.executable, "-c", BLOCKER + code], env={"PYTHONPATH": os.path.join(ROOT, "src"), **env},
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_render_config_needs_only_the_standard_library(tmp_path):
    run("""
other = outside("settings", "recorder")
BLOCKED = lambda name: name.split(".")[0] not in sys.stdlib_module_names | {"tacn_scanner"} or other(name)
import tacn_scanner.recorder.render_config
""", {"SCANNER_DATA_DIR": str(tmp_path)})


def test_api_needs_no_whisper_stack_and_opens_no_database_at_import(tmp_path):
    run("""
other = outside("settings", "calls", "db", "api")
BLOCKED = lambda name: name.split(".")[0] in {"numpy", "scipy", "ctranslate2", "faster_whisper"} or other(name)
import tacn_scanner.api.app
""", {"SCANNER_DATA_DIR": str(tmp_path)})
    assert list(tmp_path.iterdir()) == []


def test_transcriber_needs_only_the_modules_in_its_image(tmp_path):
    pytest.importorskip("numpy")
    run("""
BLOCKED = outside("settings", "calls", "db", "transcriber")
import tacn_scanner.transcriber.cli
import tacn_scanner.db.cli
""", {"SCANNER_DATA_DIR": str(tmp_path)})
