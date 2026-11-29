"""MINI_PROFILE: a small synthetic model profile, read by the real loader from its two documents.

`tests/fixtures/profiles/` holds the family `mini_v1` and its model `mini_3000` (support FULL); the loader validates
them with every rule and builds the merged view, as for a shipped profile. It holds:

- an identity plan (serial, model code, rated power) with an `accept` rule and two fallbacks;
- two live blocks (`live`, and `pv`, which is optional), one status block (the `warning` word, a u32 whose low
  word comes first in the address order) and one settings block (`config`), plus one diagnostic probe block;
- three writable settings: `output_source_priority` (enum, control tier, verified), `max_ac_charge_current`
  (number, control tier, unverified, a special raw `off`, the charge-current cap) and `bulk_charge_voltage`
  (number, advanced tier, unverified, the charge-voltage cap); the other settings are read-only;
- two rules (`ac_charge_le_total` bounds `max_ac_charge_current` from above, `float_le_bulk` bounds
  `bulk_charge_voltage` from below), the mode rule `fault_mode` on every setting, two flags, grid and energy
  policies.

`MINI_REGISTERS` is a consistent register image of a healthy unit: every block answers data, every canary, rule
and mode rule holds, and the identity reads as `MINI_IDENTITY`. Keys are canonical keys; nothing names a vendor.
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from types import MappingProxyType

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ascii_words
from custom_components.hybrid_inverter.core.state import Identity
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents

MINI_DOCUMENTS = read_profile_documents(Path(__file__).resolve().parents[1] / "fixtures" / "profiles")
MINI_PROFILE = build_catalogue(MINI_DOCUMENTS, EXTENSIONS).models["mini_3000"]
MINI_SERIAL = "MINI000001"
MINI_IDENTITY = Identity(MINI_SERIAL, MappingProxyType({"model_code": 42, "rated_power_w": 3000}))


def _at(start: int, words: Iterable[int]) -> dict[int, int]:
    return {start + offset: word for offset, word in enumerate(words)}


MINI_REGISTERS = MappingProxyType({
    **_at(0, ascii_words(MINI_SERIAL, 5)),                    # id_serial
    10: 42, 11: 3000,                                           # id_info: model code, rated power
    **_at(20, ascii_words("V1.0", 4)),                        # firmware (probe block)
    100: 1, 101: 2301, 102: 5000, 103: 42, 104: 2300, 105: 380,  # live: line mode, 230.1 V, 50 Hz, 42 W, 230 V, 380 W
    106: 265, 107: 38, 108: 100, 109: 87, 110: 35,             # 26.5 V, 3.8 A, 100 W charging, 87 %, 35 °C
    120: 3125, 121: 15, 122: 0, 123: 468,                       # pv: 312.5 V, 1.5 A, 468 W
    130: 0, 131: 0,                                             # status: no warning
    200: 0, 201: 1, 202: 400, 203: 200, 204: 284, 205: 270, 206: 5000, 207: 1,   # config
})
