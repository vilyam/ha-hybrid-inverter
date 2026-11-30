"""The profile tools: validate_profiles.py (V1-V15, and V16 against research data) and new_profile.py."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile
from custom_components.hybrid_inverter.core.types import SupportLevel
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
PROFILES = ROOT / "custom_components" / "hybrid_inverter" / "profiles"
FIXTURES = ROOT / "tests" / "fixtures"


def _run(tool: str, *args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(TOOLS / tool), *args], cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=300, check=False)


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"tool_{name}", TOOLS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _covered(catalogue: Catalogue) -> list[Profile]:
    """The models V16 covers: the full ones whose identity fields are registers (register research cannot hold
    another protocol's model)."""
    return [model for model in catalogue.models.values() if model.support == SupportLevel.FULL
            and all(isinstance(field.at, Reg) for field in model.identity.fields.values())]


def _research() -> list[dict[str, Any]]:
    """A synthetic research record per model V16 covers, written from the shipped profiles (a test of the
    comparison)."""
    catalogue = build_catalogue(read_profile_documents(PROFILES), EXTENSIONS)
    records = []
    for model in _covered(catalogue):
        matcher = {f"reg_{model.identity.fields[name].at.address}_{name}": sorted(values)
                   for name, values in model.match.items()}
        settings = [{"address": s.at.address, "write_function": 16 if s.write else None,
                     "values": [{"raw": raw} for raw, _ in model.enums[s.enum].values] if s.enum else None,
                     "confirmed_on": [{"evidence": "lcd_verified_write"}] if s.write and s.write.verified else []}
                    for s in model.settings.values()]
        records.append({"id": f"research_{model.id}", "identity": {"matcher": matcher}, "settings": settings})
    return records


def test_validate_without_research_prints_the_notice(tmp_path: Path) -> None:
    """Without --research (CI) V16 is skipped with a notice, and the shipped profiles pass from any directory."""
    run = _run("validate_profiles.py", cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines()[0].startswith("V16 skipped: pass --research <path>")
    assert f"{len(read_profile_documents(PROFILES))} profile documents: 0 problems" in run.stdout


def test_validate_with_research(tmp_path: Path) -> None:
    """With research data V16 runs: agreeing data passes, and a changed enum, FC16 record or check is reported."""
    research = tmp_path / "research.json"
    research.write_text(json.dumps(_research()), encoding="utf-8")
    run = _run("validate_profiles.py", "--research", str(research), cwd=tmp_path)
    assert run.returncode == 0 and "V16 skipped" not in run.stdout, run.stdout + run.stderr
    broken = _research()
    model2 = next(r for r in broken if r["id"] == "research_anj_4000w_24v_p1")
    by_address = {s["address"]: s for s in model2["settings"]}
    by_address[301]["values"].append({"raw": 9})
    by_address[324]["write_function"] = None
    by_address[343]["confirmed_on"] = []
    research.write_text(json.dumps(broken), encoding="utf-8")
    run = _run("validate_profiles.py", "--research", str(research), cwd=tmp_path)
    assert run.returncode == 1
    for expected in ("anj_4000w_24v_p1: V16 output_source_priority: enum raws",
                     "anj_4000w_24v_p1: V16 bulk_charge_voltage: written, but the research records no FC16 write",
                     "anj_4000w_24v_p1: V16 soc_cutoff: verified, but the research records no write checked"):
        assert expected in run.stdout, run.stdout


def test_v16_needs_a_record_for_every_full_model() -> None:
    """A full register model without a research record of its identity is a problem; an experimental one needs
    none."""
    tool = _load("validate_profiles")
    catalogue = build_catalogue(read_profile_documents(PROFILES), EXTENSIONS)
    records = _research()
    assert tool.research_problems(catalogue, records) == []
    shifted = copy.deepcopy(records)
    for record in shifted:
        matcher = record["identity"]["matcher"]
        record["identity"]["matcher"] = {key: [v + 1 for v in values] for key, values in matcher.items()}
    full = sorted(model.id for model in _covered(catalogue))
    assert full                                    # every full register model, a contributed one included
    assert sorted(tool.research_problems(catalogue, shifted)) == [
        f"{model_id}: V16 no research record has this model's identity" for model_id in full]


def _fixture(tmp_path: Path, model_code: int) -> Path:
    raw = json.loads((FIXTURES / "smg_m1.json").read_text(encoding="utf-8"))
    raw["holding"]["171"] = model_code
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_new_profile_writes_a_monitor_model_that_builds(tmp_path: Path) -> None:
    """A fixture of an unknown model becomes a monitor stub with no write, whose catalogue builds."""
    out = tmp_path / "smg_test_unit.json"
    run = _run("new_profile.py", str(_fixture(tmp_path, 4242)), "--family", "smg_classic_v1", "--id", "smg_test_unit",
               "--manufacturer", "Example", "--model", "Example 4200", "--out", str(out), cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    stub = json.loads(out.read_text(encoding="utf-8"))
    assert stub == {"schema": 1, "kind": "model", "id": "smg_test_unit", "version": 1, "extends": "smg_classic_v1",
                    "support": "monitor", "match": {"model_code": [4242], "variant": [11], "rated_power_w": [4200]},
                    "naming": {"manufacturer": "Example", "model": "Example 4200"}}
    docs = {**read_profile_documents(PROFILES), "models/smg_test_unit.json": stub}
    model = build_catalogue(docs, EXTENSIONS).models["smg_test_unit"]
    assert model.support == SupportLevel.MONITOR
    assert all(spec.write is None for spec in model.settings.values())


def test_new_profile_refuses_what_would_not_build(tmp_path: Path) -> None:
    """A fixture of a shipped model overlaps its match (V10); an unknown family or an existing file is refused."""
    out = tmp_path / "copy.json"
    common = ("--manufacturer", "Example", "--model", "Example", "--out", str(out))
    run = _run("new_profile.py", str(_fixture(tmp_path, 30723)), "--family", "smg_classic_v1", "--id", "copy",
               *common, cwd=tmp_path)
    assert run.returncode == 1 and "V10 match: overlaps the match of anl_4200t_24l_w" in run.stdout
    assert not out.exists()
    run = _run("new_profile.py", str(_fixture(tmp_path, 4242)), "--family", "no_family", "--id", "copy", *common,
               cwd=tmp_path)
    assert run.returncode == 1 and not out.exists()
    out.write_text("{}", encoding="utf-8")
    run = _run("new_profile.py", str(_fixture(tmp_path, 4242)), "--family", "smg_classic_v1", "--id", "copy",
               *common, cwd=tmp_path)
    assert run.returncode == 1 and out.read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize(("codec", "words", "expected"),
                         [("u16", [7], 7), ("s16", [0xFFFE], -2), ("u32", [1, 2], 65538)])
def test_read_register(codec: str, words: list[int], expected: int) -> None:
    """new_profile reads u16, s16 and u32 match values, the high word first."""
    tool = _load("new_profile")
    reg = tool.Reg(10, tool.Codec(codec), low=11 if codec == "u32" else None)
    assert tool.read_register(reg, dict(zip((10, 11), words))) == expected
