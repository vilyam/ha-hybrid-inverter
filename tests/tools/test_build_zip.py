"""tools/build_zip.py: the release archive holds the integration folder only, without caches, under its version."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FOLDER = Path("custom_components") / "hybrid_inverter"


def _tree(tmp_path: Path) -> Path:
    """The tool and the integration folder, with the caches a Python run leaves behind planted in it."""
    tree = tmp_path / "repo"
    (tree / "tools").mkdir(parents=True)
    shutil.copy2(ROOT / "tools" / "build_zip.py", tree / "tools" / "build_zip.py")
    shutil.copytree(ROOT / FOLDER, tree / FOLDER, ignore=shutil.ignore_patterns("__pycache__"))
    for folder in (tree / FOLDER / "__pycache__", tree / FOLDER / "core" / "__pycache__"):
        folder.mkdir(exist_ok=True)
        (folder / "const.cpython-313.pyc").write_bytes(b"\0compiled")
    (tree / FOLDER / "stray.pyc").write_bytes(b"\0compiled")
    return tree


def _build(tree: Path, out: Path) -> Path:
    result = subprocess.run([sys.executable, "-B", str(tree / "tools" / "build_zip.py"), "--out", str(out)],
                            cwd=tree, capture_output=True, text=True,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=120, check=False)
    assert result.returncode == 0, result.stderr
    [archive] = out.glob("*.zip")
    return archive


def test_the_archive_holds_the_integration_folder_only(tmp_path: Path) -> None:
    """Every file of custom_components/hybrid_inverter/ and nothing else; no cache; named by the manifest version."""
    tree = _tree(tmp_path)
    archive = _build(tree, tmp_path / "out")
    version = json.loads((ROOT / FOLDER / "manifest.json").read_text(encoding="utf-8"))["version"]
    assert archive.name == f"hybrid_inverter-{version}.zip"
    with zipfile.ZipFile(archive) as opened:
        names = opened.namelist()
        assert json.loads(opened.read(f"{FOLDER.as_posix()}/manifest.json"))["version"] == version
        assert opened.testzip() is None
    assert all(name.startswith(f"{FOLDER.as_posix()}/") for name in names)
    assert not [name for name in names if "__pycache__" in name or name.endswith(".pyc")]
    shipped = {path.relative_to(ROOT).as_posix() for path in (ROOT / FOLDER).rglob("*")
               if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"}
    assert sorted(names) == names and set(names) == shipped


def test_the_same_tree_builds_the_same_archive(tmp_path: Path) -> None:
    """Sorted entries with a fixed date: two builds are byte for byte equal."""
    tree = _tree(tmp_path)
    first, second = _build(tree, tmp_path / "a"), _build(tree, tmp_path / "b")
    assert first.read_bytes() == second.read_bytes()
