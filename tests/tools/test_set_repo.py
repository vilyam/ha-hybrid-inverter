"""tools/set_repo.py on a copy of the tree: the repository replaced wherever it is spelled, and nothing else."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = "custom_components/hybrid_inverter/manifest.json"
CONSTANTS = "custom_components/hybrid_inverter/const.py"
MANAGED = frozenset({MANIFEST, CONSTANTS, "README.md", "README.uk.md", "CHANGELOG.md"})
NEW = ("alice", "ha-hybrid-inverter")


def _current() -> tuple[str, str]:
    """The repository the tree names: OWNER/REPO as shipped, the maintainers' own once tools/set_repo.py has run."""
    documentation = json.loads((ROOT / MANIFEST).read_text(encoding="utf-8"))["documentation"]
    owner, repo = documentation.removeprefix("https://github.com/").split("/")[:2]
    return owner, repo


CURRENT = _current()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A copy of the repository, so the tool rewrites the copy (it works on the tree it lives in)."""
    copy = tmp_path / "repo"
    shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".git", "*.zip"))
    return copy


def run(tree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(tree / "tools" / "set_repo.py"), *args], cwd=tree,
                          capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                          timeout=120, check=False)


def digests(tree: Path) -> dict[str, str]:
    return {path.relative_to(tree).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(tree.rglob("*")) if path.is_file()}


def replaced(text: str, owner: str, repo: str) -> str:
    """The tree's text with its repository replaced, spelled out independently of the tool."""
    old_owner, old_repo = CURRENT
    return (text.replace(f"github.com/{old_owner}/{old_repo}", f"github.com/{owner}/{repo}")
            .replace(f"github.com%2F{old_owner}%2F{old_repo}", f"github.com%2F{owner}%2F{repo}")
            .replace(f"owner={old_owner}&repository={old_repo}", f"owner={owner}&repository={repo}")
            .replace(f'REPOSITORY = "{old_owner}/{old_repo}"', f'REPOSITORY = "{owner}/{repo}"')
            .replace(f'"@{old_owner}"', f'"@{owner}"'))


def test_the_shipped_tree_names_the_placeholder_everywhere(tree: Path) -> None:
    """Every managed file names the tree's one repository: OWNER/REPO in the archive, the maintainers' own after
    tools/set_repo.py."""
    assert run(tree, "--check").returncode == 0
    assert run(tree, "--check", "/".join(CURRENT)).returncode == 0
    for name in MANAGED:
        assert CURRENT[0] in (tree / name).read_text(encoding="utf-8"), name


def test_rewrites_the_managed_files_and_nothing_else(tree: Path) -> None:
    """The manifest, REPOSITORY and every link and badge of the README pair and the CHANGELOG, and only those."""
    before = digests(tree)
    texts = {name: (tree / name).read_text(encoding="utf-8") for name in MANAGED}
    result = run(tree, "/".join(NEW))
    assert result.returncode == 0, result.stdout + result.stderr
    after = digests(tree)
    assert {name for name in after if after[name] != before.get(name)} == MANAGED
    assert set(after) == set(before)
    for name, text in texts.items():
        assert (tree / name).read_text(encoding="utf-8") == replaced(text, *NEW), name
    manifest = json.loads((tree / MANIFEST).read_text(encoding="utf-8"))
    assert manifest["codeowners"] == ["@alice"]
    assert manifest["documentation"] == "https://github.com/alice/ha-hybrid-inverter"
    assert manifest["issue_tracker"] == "https://github.com/alice/ha-hybrid-inverter/issues"
    assert 'REPOSITORY = "alice/ha-hybrid-inverter"' in (tree / CONSTANTS).read_text(encoding="utf-8")
    assert run(tree, "--check").returncode == 0
    assert run(tree, "--check", "alice/ha-hybrid-inverter").returncode == 0
    assert run(tree, "--check", "/".join(CURRENT)).returncode == 1


def test_a_second_run_changes_nothing(tree: Path) -> None:
    """The tool is idempotent."""
    assert run(tree, "/".join(NEW)).returncode == 0
    once = digests(tree)
    result = run(tree, "/".join(NEW))
    assert result.returncode == 0 and "0 files changed" in result.stdout
    assert digests(tree) == once


def test_another_value_replaces_the_current_one(tree: Path) -> None:
    """The current repository is read from the manifest, whatever it is."""
    texts = {name: (tree / name).read_text(encoding="utf-8") for name in MANAGED}
    assert run(tree, "/".join(NEW)).returncode == 0
    assert run(tree, "bob/Other.Repo_2").returncode == 0
    for name, text in texts.items():
        now = (tree / name).read_text(encoding="utf-8")
        assert now == replaced(text, "bob", "Other.Repo_2") and "alice" not in now, name
    assert run(tree, "--check").returncode == 0


def test_check_finds_a_stray_reference(tree: Path) -> None:
    """One link to another repository fails --check, and a replacement then writes nothing."""
    assert run(tree, "/".join(NEW)).returncode == 0
    readme = tree / "README.uk.md"
    readme.write_text(readme.read_text(encoding="utf-8") + "\n[old](https://github.com/OWNER/REPO/issues)\n",
                      encoding="utf-8")
    result = run(tree, "--check")
    assert result.returncode == 1 and "README.uk.md" in result.stdout and "OWNER/REPO" in result.stdout
    before = digests(tree)
    assert run(tree, "carol/x").returncode == 1
    assert digests(tree) == before


@pytest.mark.parametrize("argument", ["alice", "a/b/c", "-bad/x", "bad-/x", "a/..", "a/.",
                                      "https://github.com/a/b", "a b/c", "a/b c", f"{'o' * 40}/r", "a/", "/r"])
def test_a_malformed_argument_exits_2_and_changes_nothing(tree: Path, argument: str) -> None:
    """Only a GitHub owner (1-39 letters, digits or inner hyphens) and repository name pass."""
    before = digests(tree)
    assert run(tree, argument).returncode == 2
    assert run(tree, "--check", argument).returncode == 2
    assert digests(tree) == before


def test_the_longest_owner_passes(tree: Path) -> None:
    """A 39-character owner is GitHub's maximum, so it is accepted."""
    assert run(tree, f"{'o' * 39}/r").returncode == 0
