"""Every Home Assistant name the glue imports is bound where the glue imports it from (tools/check_ha_api.py).

It runs only when HA_SRC_ROOT names a Home Assistant source tree (fetched by tools/fetch_ha_modules.py): the
homeassistant package folder, or the folder that holds it. The checker's own cases need no tree.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from . import ROOT

TOOL = ROOT / "tools" / "check_ha_api.py"


def _tool() -> ModuleType:
    """tools/check_ha_api.py, loaded by path."""
    spec = importlib.util.spec_from_file_location("tool_check_ha_api", TOOL)
    assert spec is not None and spec.loader is not None
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def test_ha_src_root_names_the_package_or_the_folder_that_holds_it(tmp_path: Path) -> None:
    """Both spellings of the tree reach the same folder; anything else is refused."""
    tool = _tool()
    (tmp_path / "homeassistant").mkdir()
    assert tool.tree_root(str(tmp_path)) == tool.tree_root(str(tmp_path / "homeassistant")) == tmp_path
    assert tool.tree_root(str(tmp_path / "nothing")) is None and tool.tree_root(None) is None


def test_a_tree_without_a_module_names_the_command_that_completes_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A missing module fails with the fetch line for the tree's folder; missing names alone fail without it."""
    tool = _tool()
    hint = f"a fetched tree is completed by: python tools/fetch_ha_modules.py --tag <its tag> --out {tmp_path}"
    (tmp_path / "homeassistant").mkdir()
    monkeypatch.setenv("HA_SRC_ROOT", str(tmp_path / "homeassistant"))
    assert tool.main() == 1 and hint in capsys.readouterr().out.splitlines()
    modules = {entry[0] for entry in (*tool.glue_imports(), *tool.REQUIRED, *tool.MEMBERS)}
    for module in modules:                       # every module the check reads, empty: no module missing, all names
        path = tmp_path.joinpath(*module.split(".")).with_suffix(".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert tool.main() == 1 and "fetch_ha_modules" not in capsys.readouterr().out


def test_ha_api_names() -> None:
    """tools/check_ha_api.py exits 0 against HA_SRC_ROOT."""
    if not os.environ.get("HA_SRC_ROOT"):
        pytest.skip("HA_SRC_ROOT is not set")
    run = subprocess.run([sys.executable, "-B", str(TOOL)], cwd=ROOT, capture_output=True, text=True,
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=600, check=False)
    assert run.returncode == 0, f"check_ha_api.py exited {run.returncode}\n{run.stdout}\n{run.stderr}"
