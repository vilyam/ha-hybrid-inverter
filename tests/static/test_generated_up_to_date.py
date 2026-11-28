"""Every generated file is up to date: each generator's `--check` exits 0."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from . import ROOT

GENERATORS = ("gen_translations.py", "gen_fsm_docs.py", "gen_support_matrix.py", "gen_brand_icons.py",
              "set_repo.py")


@pytest.mark.parametrize("tool", GENERATORS)
def test_generator_check(tool: str) -> None:
    """`tools/<tool> --check` passes."""
    path = ROOT / "tools" / tool
    run = subprocess.run([sys.executable, "-B", str(path), "--check"], cwd=ROOT, capture_output=True, text=True,
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=600, check=False)
    assert run.returncode == 0, f"tools/{tool} --check exited {run.returncode}\n{run.stdout}\n{run.stderr}"
