"""Runs the frontend checks (tests/test_frontend_app.mjs) with the rest of the suite."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")


@pytest.mark.parametrize(
    "args", [["--check", "frontend/app.js"], ["--test", "tests/test_frontend_app.mjs"]], ids=["syntax", "behaviour"]
)
def test_frontend(args):
    result = subprocess.run([NODE, *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
