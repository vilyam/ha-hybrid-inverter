"""The shipped catalogue and the register fixtures as the tests read them: which family reads a fixture, as which
identity, and which fixtures belong to a profile.

A fixture is `tests/fixtures/<name>.json` (a register image with a synthetic serial); its simulator oracle
`<name>.sim.json` serves the wire suites only. A fixture belongs to its family's view, and to the model its identity
resolves to, so a new model or family needs no Python here.
"""
from __future__ import annotations

from functools import cache

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.core.effects import Response
from custom_components.hybrid_inverter.engines.modbus_blocks import MODBUS_BLOCKS
from custom_components.hybrid_inverter.core.identity import classify, resolve
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile
from custom_components.hybrid_inverter.core.state import Identity, ReadingKind
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from tests.support.builders import FIXTURES, fixture_regs
from tests.support.stubkit import PACKAGE_DIR

REGISTER_FIXTURES = tuple(sorted(path.name.removesuffix(".json") for path in FIXTURES.glob("*.json")
                                 if not path.name.endswith(".sim.json")))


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
    """Every identity block and block of a profile as the fixture's unit answers it (zeros where it holds none)."""
    regs = fixture_regs(fixture)
    return {block.key: tuple(regs.get(block.start + i, 0) for i in range(block.count))
            for block in (*profile.identity.blocks, *profile.blocks)}


@cache
def identity_of(fixture: str) -> tuple[str, Identity] | None:
    """The fixture's family and identity as the probe reads them: the first family in probe order reading VALID."""
    for family in sorted(shipped_catalogue().families.values(), key=lambda f: f.probe_order):
        reading = classify(responses(family, fixture), family, MODBUS_BLOCKS)
        if reading.kind == ReadingKind.VALID and reading.identity is not None:
            return family.id, reading.identity
    return None


def fixtures_of(profile: Profile) -> list[str]:
    """The register fixtures of a profile: its family's, and for a model those whose identity resolves to it."""
    found = []
    for fixture in REGISTER_FIXTURES:
        read = identity_of(fixture)
        if read is None or read[0] != profile.family_id:
            continue
        if profile.id == profile.family_id or resolve(read[1], shipped_catalogue(), read[0]).profile_id == profile.id:
            found.append(fixture)
    return found
