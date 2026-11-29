"""tools/scrub.py: a real serial leaves a dump, from its registers and its text, in its format, and twice is once."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.canon import SERIAL
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ascii_text, ascii_words
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "scrub.py"
CATALOGUE = build_catalogue(read_profile_documents(ROOT / "custom_components" / "hybrid_inverter" / "profiles"), EXTENSIONS)
# fixture, its profile, and a made-up serial in the family's real format (never a real unit's)
CASES = {"smg": ("smg_m1", "anl_4200t_24l_w", "73015624098813"), "cvte": ("cvte_6k5", "cvte_3ku_6k5", "Q1234r56789012")}


def serial_span(profile_id: str) -> range:
    profile = CATALOGUE.models[profile_id]
    at = profile.identity.fields[SERIAL].at
    return range(at.address, at.address + at.words)


def holding(name: str) -> dict[int, int]:
    raw = json.loads((ROOT / "tests" / "fixtures" / f"{name}.json").read_text(encoding="utf-8"))["holding"]
    return {int(address): value for address, value in raw.items()}


def run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(TOOL), *map(str, args)], cwd=ROOT, capture_output=True,
                          text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=120, check=False)


def dump(tmp_path: Path, name: str, profile_id: str, serial: str) -> tuple[Path, dict[int, int]]:
    """A register dump as tools/dump_registers.py writes one, carrying `serial` in its registers and its text."""
    registers = holding(name)
    span = serial_span(profile_id)
    registers.update(zip(span, ascii_words(serial, len(span)), strict=True))
    about = {"tool": "dump_registers", "profile": profile_id, "serial": serial, "host": "converter.local",
             "port": "/dev/ttyUSB0", "note": f"bench read of unit {serial}"}
    path = tmp_path / f"{name}.dump.json"
    path.write_text(json.dumps({"about": about, "holding": {str(a): v for a, v in registers.items()}}), "utf-8")
    return path, registers


def same_format(a: str, b: str) -> bool:
    kinds = (str.isdigit, str.isupper, str.islower)
    return len(a) == len(b) and all([k(x) for k in kinds] == [k(y) for k in kinds] for x, y in zip(a, b))


@pytest.mark.parametrize("family", sorted(CASES))
def test_the_serial_is_replaced_in_the_registers_and_the_text(tmp_path: Path, family: str) -> None:
    """The registers hold a synthetic serial of the same format, the text holds no copy of the real one."""
    name, profile_id, serial = CASES[family]
    source, registers = dump(tmp_path, name, profile_id, serial)
    out = tmp_path / f"{name}.json"
    result = run(source, "--out", out)
    assert result.returncode == 0, result.stderr
    text = out.read_text(encoding="utf-8")
    fixture: dict[str, Any] = json.loads(text)
    scrubbed = {int(address): value for address, value in fixture["holding"].items()}
    span = serial_span(profile_id)
    new = ascii_text(scrubbed[address] for address in span)
    assert new != serial and same_format(new, serial)
    assert {a: v for a, v in scrubbed.items() if a not in span} == {a: v for a, v in registers.items() if a not in span}
    assert serial not in text
    words = [str(word) for word in ascii_words(serial, len(span))]
    assert ", ".join(words) not in ", ".join(str(scrubbed[a]) for a in sorted(scrubbed))
    about = fixture["about"]                     # the diagnostics' redaction masks the new serial wherever it is
    assert about["serial"] == "…" + new[-4:] and about["note"] == f"bench read of unit …{new[-4:]}"
    assert about["host"] == "**REDACTED**" and about["port"] == "/dev/ttyUSB0"


@pytest.mark.parametrize("family", sorted(CASES))
def test_a_second_run_is_a_no_op(tmp_path: Path, family: str) -> None:
    """Scrubbing a scrubbed fixture gives the same bytes."""
    name, profile_id, serial = CASES[family]
    source, _ = dump(tmp_path, name, profile_id, serial)
    once, twice = tmp_path / "once.json", tmp_path / "twice.json"
    assert run(source, "--out", once).returncode == 0
    assert run(once, "--out", twice).returncode == 0
    assert once.read_bytes() == twice.read_bytes()


def test_a_diagnostics_download_needs_a_serial_and_becomes_a_fixture(tmp_path: Path) -> None:
    """The raw blocks of a download land at their addresses; its zeroed serial registers take --serial."""
    profile = CATALOGUE.models["anl_4200t_24l_w"]
    registers = holding("smg_m1")
    blocks = {b.key: b for b in (*profile.identity.blocks, *profile.blocks)}
    raw: dict[str, Any] = {key: [registers.get(b.start + i, 0) for i in range(b.count)] for key, b in blocks.items()}
    raw["id_serial"] = [0] * blocks["id_serial"].count
    raw["reg420"] = "exception_02"
    download = tmp_path / "download.json"
    document = {"home_assistant": {}, "data": {"profile": {"id": profile.id}, "raw": raw}}
    download.write_text(json.dumps(document), "utf-8")
    refused = run(download)
    assert refused.returncode == 1 and "--serial" in refused.stderr
    assert run(download, "--serial", "bad serial!").returncode == 1
    out = tmp_path / "fixture.json"
    assert run(download, "--serial", "10000000000005", "--out", out).returncode == 0
    scrubbed = {int(a): v for a, v in json.loads(out.read_text(encoding="utf-8"))["holding"].items()}
    span = serial_span(profile.id)
    assert ascii_text(scrubbed[a] for a in span) == "10000000000005"
    assert blocks["reg420"].start not in scrubbed
    assert all(scrubbed[b.start + i] == registers.get(b.start + i, 0) for key, b in blocks.items()
               if key not in ("reg420", "id_serial") for i in range(b.count))


def test_a_profile_it_does_not_know_is_refused(tmp_path: Path) -> None:
    """A dump naming no shipped profile is not guessed at."""
    source, _ = dump(tmp_path, "smg_m1", "anl_4200t_24l_w", "73015624098813")
    result = run(source, "--profile", "no_such_profile")
    assert result.returncode == 1 and "no_such_profile" in result.stderr
