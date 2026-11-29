"""tools/gen_support_matrix.py: the README pair and docs/support-matrix.md match the catalogue; --check sees drift."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.types import SupportLevel, Tier
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents

ROOT = Path(__file__).resolve().parents[2]
CATALOGUE = build_catalogue(read_profile_documents(ROOT / "custom_components" / "hybrid_inverter" / "profiles"), EXTENSIONS)
BLOCK = re.compile(r"<!-- support-matrix:start -->\n(.*?)<!-- support-matrix:end -->", re.DOTALL)
READMES = ("README.md", "README.uk.md")


def rows(name: str) -> list[list[str]]:
    """The cells of the generated table between the markers of a README (header and rule dropped)."""
    match = BLOCK.search((ROOT / name).read_text(encoding="utf-8"))
    assert match, f"{name} has no support-matrix block"
    lines = [line for line in match[1].splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def counts(model: Profile) -> tuple[int, int, int, int]:
    """Control-tier, advanced-tier, owner-level and verified writable settings, counted from the profile alone."""
    writes = [spec.write for spec in model.settings.values() if spec.write is not None]
    control = sum(1 for write in writes if write.tier == Tier.CONTROL)
    owner = sum(1 for write in writes if write.tier == Tier.CONTROL and write.verified is not None)
    verified = sum(1 for write in writes if write.verified is not None)
    return control, len(writes) - control, owner, verified


@pytest.mark.parametrize("name", READMES)
def test_every_model_has_its_row(name: str) -> None:
    """One row per model, with its support level, its writes per tier and level, and its verified settings."""
    table = rows(name)
    for model in CATALOGUE.models.values():
        [row] = [row for row in table if row[1] == f"`{model.id}`"]
        assert row[3].startswith(f"**{model.support.upper()}**")
        if model.support != SupportLevel.FULL:
            assert row[4] == row[5] == "—"
            continue
        control, advanced, owner, verified = counts(model)
        assert [int(n) for n in re.findall(r"\d+", row[4])] == [control, advanced, owner]
        assert row[5].startswith(f"{verified} (") if verified else not re.search(r"\d", row[5])


@pytest.mark.parametrize("name", READMES)
def test_every_family_lists_its_identities_without_a_model(name: str) -> None:
    """One row per fallback row of each family, in order, with its support level."""
    table = rows(name)
    for family in CATALOGUE.families.values():
        found = [row for row in table if row[1] == f"`{family.id}`"]
        wanted = [f"**{row.support.upper()}**" for row in family.identity.fallbacks]
        assert [row[3].split()[0] for row in found] == wanted
    assert len(table) == len(CATALOGUE.models) + sum(len(f.identity.fallbacks) for f in CATALOGUE.families.values())


def test_the_full_page_holds_every_family_model_setting_and_source() -> None:
    """docs/support-matrix.md: a section per family and model, each writable setting and each source id."""
    page = (ROOT / "docs" / "support-matrix.md").read_text(encoding="utf-8")
    for family in CATALOGUE.families.values():
        assert f"## `{family.id}`" in page and all(f"`{source.id}`" in page for source in family.sources)
    for model in CATALOGUE.models.values():
        section = page.split(f"### `{model.id}`", 1)[1].split("\n## ", 1)[0].split("\n### ", 1)[0]
        written = [key for key, spec in model.settings.items() if spec.write is not None]
        listed = [line for line in section.splitlines() if line.startswith("| ") and "(`" in line]
        assert len(listed) == len(written) and all(f"(`{key}`)" in section for key in written), model.id


def _copy(tmp_path: Path) -> Path:
    tree = tmp_path / "repo"
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".git", "*.zip"))
    return tree


def _run(tree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(tree / "tools" / "gen_support_matrix.py"), *args], cwd=tree,
                          capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                          timeout=300, check=False)


@pytest.mark.parametrize("target, change", [
    ("README.md", lambda text: text.replace("6 control + 12 advanced", "6 control + 11 advanced")),
    ("README.uk.md", lambda text: text.replace("| поки немає |", "| немає |")),
    ("docs/support-matrix.md", lambda text: text.replace("`owner_lcd_m2`", "`owner`", 1)),
    ("README.md", lambda text: text.replace("<!-- support-matrix:end -->", "")),
], ids=["readme", "readme-uk", "full-page", "markers"])
def test_check_fails_on_a_stale_table_and_the_tool_repairs_it(tmp_path: Path, target: str, change) -> None:
    """--check passes on the tree, fails once a generated table changes, and the generator writes it back."""
    tree = _copy(tmp_path)
    assert _run(tree, "--check").returncode == 0
    path = tree / target
    stale = change(path.read_text(encoding="utf-8"))
    assert stale != path.read_text(encoding="utf-8")
    path.write_text(stale, encoding="utf-8")
    result = _run(tree, "--check")
    assert result.returncode == 1 and target in result.stdout
    if "support-matrix:end" in stale:
        assert _run(tree).returncode == 0
        assert _run(tree, "--check").returncode == 0
        assert path.read_text(encoding="utf-8") == (ROOT / target).read_text(encoding="utf-8")
