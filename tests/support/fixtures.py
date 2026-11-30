"""The shipped catalogue and the fixtures as the tests read them: which family reads a fixture, as which identity,
and which fixtures belong to a profile.

A fixture is `tests/fixtures/<name>.json`, a unit with a synthetic serial: a register fixture holds a register image
(`holding`, by address), a text fixture a text protocol's replies (`replies`, each command's reply as its fields). A
register fixture's simulator oracle `<name>.sim.json` serves the wire suites only. A fixture belongs to its family's
view, and to the model its identity resolves to, so a new model or family needs no Python here.
"""
from __future__ import annotations

import json
from functools import cache

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.core.effects import Response
from custom_components.hybrid_inverter.core.identity import classify, resolve
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile
from custom_components.hybrid_inverter.core.state import Identity, ReadingKind
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from tests.support.builders import FIXTURES, fixture_regs, fixture_replies
from tests.support.stubkit import PACKAGE_DIR


def _named(kind: str) -> tuple[str, ...]:
    """The names of the fixtures that hold `kind`: `holding` (register fixtures) or `replies` (text fixtures)."""
    paths = (path for path in FIXTURES.glob("*.json") if not path.name.endswith(".sim.json"))
    return tuple(sorted(path.name.removesuffix(".json") for path in paths
                        if kind in json.loads(path.read_text(encoding="utf-8"))))


REGISTER_FIXTURES, TEXT_FIXTURES = _named("holding"), _named("replies")


@cache
def shipped_catalogue() -> Catalogue:
    """The shipped catalogue, read once."""
    return build_catalogue(read_profile_documents(PACKAGE_DIR / "profiles"), EXTENSIONS)


def shipped_profile(profile_id: str) -> Profile:
    """A shipped model or family view by id."""
    catalogue = shipped_catalogue()
    profile = catalogue.models.get(profile_id) or catalogue.families.get(profile_id)
    assert profile is not None, f"{profile_id} is not shipped"
    return profile


def shipped_ids() -> tuple[str, ...]:
    """Every shipped profile id: the family views, then the models."""
    catalogue = shipped_catalogue()
    return (*catalogue.families, *catalogue.models)


def responses(profile: Profile, fixture: str) -> dict[str, Response]:
    """Every block of a profile that the fixture's unit answers, as it answers it: a register fixture each block that
    reads registers (zeros where it holds none), a text fixture each block whose request names a command it holds. A
    family gets nothing from a fixture of the other kind, so the probe order alone decides which family reads one."""
    requests = {block.key: block.request() for block in profile.every_block}
    if fixture in REGISTER_FIXTURES:
        regs = fixture_regs(fixture)
        return {key: tuple(regs.get(request.address + offset, 0) for offset in range(request.count))
                for key, request in requests.items() if isinstance(request, ReadRegisters)}
    replies = fixture_replies(fixture)
    return {key: tuple(replies[command]) for key, request in requests.items()
            if (command := getattr(request, "command", None)) in replies}


@cache
def identity_of(fixture: str) -> tuple[str, Identity] | None:
    """The fixture's family and identity as the probe reads them: the first family in probe order reading VALID."""
    for family in sorted(shipped_catalogue().families.values(), key=lambda f: f.probe_order):
        reading = classify(responses(family, fixture), family)
        if reading.kind == ReadingKind.VALID and reading.identity is not None:
            return family.id, reading.identity
    return None


def fixtures_of(profile: Profile) -> list[str]:
    """The fixtures of a profile, of either kind: its family's, and for a model those whose identity resolves to it."""
    found = []
    for fixture in (*REGISTER_FIXTURES, *TEXT_FIXTURES):
        read = identity_of(fixture)
        if read is None or read[0] != profile.family_id:
            continue
        if profile.id == profile.family_id or resolve(read[1], shipped_catalogue(), read[0]).profile_id == profile.id:
            found.append(fixture)
    return found
