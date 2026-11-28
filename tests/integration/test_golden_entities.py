"""Golden entity snapshots: the entities of every shipped profile, per support it resolves to and per allowed level.

`tests/golden/entities_<profile>.json` holds `build_specs` for each view `<support>/<level>`: the supports a model
declares or a family view's fallbacks give, at every control level the options offer for that support (a read-only
or diagnostics-only entry has the monitor level only). Each entity is one line: key, platform, category, unit,
device and state class, precision, options or event types, and whether it is enabled by default without and with
PV. The files are generated; review their diff in a pull request like any other change:

    python -m tests.integration.test_golden_entities            write the files
    python -m tests.integration.test_golden_entities --check    exit 1 when one is stale, missing or extra
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pytest

if __name__ == "__main__":         # the generator runs outside pytest: register the package without its HA glue
    from tools._core import bootstrap
    bootstrap()

from custom_components.hybrid_inverter.core.entities import build_specs  # noqa: E402
from custom_components.hybrid_inverter.core.i18n import options_variant  # noqa: E402
from custom_components.hybrid_inverter.core.keys import PAGE_CONTROL  # noqa: E402
from custom_components.hybrid_inverter.core.options import MENUS  # noqa: E402
from custom_components.hybrid_inverter.core.profile import Profile  # noqa: E402
from custom_components.hybrid_inverter.core.specs import EntitySpec  # noqa: E402
from custom_components.hybrid_inverter.core.state import InstallFacts  # noqa: E402
from custom_components.hybrid_inverter.core.types import ControlLevel, SupportLevel  # noqa: E402
from tests.support.fixtures import shipped_catalogue  # noqa: E402

GOLDEN = Path(__file__).resolve().parents[1] / "golden"
_FACTS = (InstallFacts(has_pv=False), InstallFacts(has_pv=True))


def profiles() -> dict[str, Profile]:
    """Every shipped family view and model, by id."""
    catalogue = shipped_catalogue()
    return dict(sorted({**catalogue.families, **catalogue.models}.items()))


def supports(profile: Profile) -> tuple[SupportLevel, ...]:
    """A model's declared support, or the supports a family view's fallbacks resolve to, in their order."""
    if profile.support is not None:
        return (profile.support,)
    return tuple(dict.fromkeys(fallback.support for fallback in profile.identity.fallbacks))


def levels(support: SupportLevel) -> tuple[ControlLevel, ...]:
    """The control levels an entry of this support can have: its options offer the control page, or monitor only."""
    menu = MENUS[options_variant(ControlLevel.MONITOR, support)]["init"]
    return tuple(ControlLevel) if PAGE_CONTROL in menu else (ControlLevel.MONITOR,)


def _shape(spec: EntitySpec) -> dict[str, Any]:
    return {"key": spec.key, "platform": str(spec.platform), "category": str(spec.category), "unit": spec.unit,
            "device_class": spec.device_class, "state_class": spec.state_class, "precision": spec.precision,
            "options": None if spec.options is None else list(spec.options),
            "event_types": None if spec.event_types is None else list(spec.event_types)}


def view(profile: Profile, support: SupportLevel, level: ControlLevel) -> list[dict[str, Any]]:
    """One line per entity of a view; has_pv may change nothing but whether an entity is enabled by default."""
    bare, solar = (build_specs(profile, support, level, facts) for facts in _FACTS)
    if [_shape(spec) for spec in bare] != [_shape(spec) for spec in solar]:
        raise ValueError(f"{profile.id} {support}/{level}: has_pv changes more than the defaults")
    return [{**_shape(a), "enabled_default": {"without_pv": a.enabled_default, "with_pv": b.enabled_default}}
            for a, b in zip(bare, solar, strict=True)]


def snapshot(profile: Profile) -> dict[str, Any]:
    """A profile's golden document."""
    return {"profile": profile.id, "views": {f"{support}/{level}": view(profile, support, level)
                                             for support in supports(profile) for level in levels(support)}}


def render(document: dict[str, Any]) -> str:
    """The document as JSON with one entity per line, so a pull request shows each changed entity as a line."""
    views = [f"    {json.dumps(name)}: [\n" + ",\n".join(f"      {json.dumps(line, ensure_ascii=False)}"
                                                    for line in lines) + "\n    ]"
             for name, lines in document["views"].items()]
    return f'{{\n  "profile": {json.dumps(document["profile"])},\n  "views": {{\n' + ",\n".join(views) + "\n  }\n}\n"


def files() -> dict[str, str]:
    """Every golden file's name and text."""
    return {f"entities_{profile_id}.json": render(snapshot(profile)) for profile_id, profile in profiles().items()}


def main(argv: list[str] | None = None) -> int:
    """Write the golden files, or with --check report the stale ones; return 1 when --check finds any."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    check = parser.parse_args(argv).check
    wanted = files()
    present = {path.name for path in GOLDEN.glob("entities_*.json")}
    stale = sorted(name for name, text in wanted.items()
                   if not (GOLDEN / name).is_file() or (GOLDEN / name).read_text(encoding="utf-8") != text)
    extra = sorted(present - set(wanted))
    if check:
        for name in stale:
            print(f"stale: tests/golden/{name}")
        for name in extra:
            print(f"extra: tests/golden/{name} (no shipped profile of that id)")
        if stale or extra:
            print("run: python -m tests.integration.test_golden_entities")
            return 1
        print(f"tests/golden: {len(wanted)} entity snapshots up to date")
        return 0
    GOLDEN.mkdir(exist_ok=True)
    for name in stale:
        (GOLDEN / name).write_text(wanted[name], encoding="utf-8")
    for name in extra:
        (GOLDEN / name).unlink()
    print(f"tests/golden: {len(stale)} written, {len(extra)} removed, {len(wanted) - len(stale)} unchanged")
    return 0


@pytest.mark.parametrize("profile_id", sorted(profiles()))
def test_the_golden_entities_are_those_build_specs_gives(profile_id: str) -> None:
    """Every view of the profile equals its golden file, entity by entity, and the file is rendered as generated."""
    path = GOLDEN / f"entities_{profile_id}.json"
    expected = snapshot(profiles()[profile_id])
    assert json.loads(path.read_text(encoding="utf-8")) == expected
    assert path.read_text(encoding="utf-8") == render(expected)


def test_the_golden_files_are_the_shipped_profiles() -> None:
    """One file per shipped profile and no other; --check agrees."""
    assert {path.name for path in GOLDEN.glob("entities_*.json")} == set(files())
    assert main(["--check"]) == 0


def test_the_generator_writes_and_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In an empty folder it writes every file; --check then passes, and fails on a one-byte change or an extra."""
    monkeypatch.setattr(sys.modules[__name__], "GOLDEN", tmp_path)
    assert main(["--check"]) == 1 and main([]) == 0 and main(["--check"]) == 0
    first = sorted(tmp_path.iterdir())[0]
    first.write_text(first.read_text(encoding="utf-8").replace('"key"', '"kex"', 1), encoding="utf-8")
    assert main(["--check"]) == 1 and main([]) == 0 and main(["--check"]) == 0
    (tmp_path / "entities_retired_model.json").write_text("{}\n", encoding="utf-8")
    assert main(["--check"]) == 1 and main([]) == 0 and not (tmp_path / "entities_retired_model.json").exists()


if __name__ == "__main__":
    sys.exit(main())
