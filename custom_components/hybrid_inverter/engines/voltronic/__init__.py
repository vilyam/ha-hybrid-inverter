"""Voltronic Power's text protocols PI30 and PI18 (DEVELOPING §2.4): two engines that share the envelope (`crc.py`),
the query block, the location kinds and the setters (`locations.py`), and the rules (`engine.py`).

PI30 numbers are decimals in engineering units and a reply ends at its first CR; PI18 numbers are integers in fixed
units and a data reply carries its length. The facts come from public sources: the vendor's protocol documents as
mirrored in jblance/mpp-solar, and the implementations jblance/mpp-solar (MIT) and gch1p/inverter-tools
(BSD-3-Clause); no code of either is included. `PI30` and `PI18` are the one instance of each.
"""
from __future__ import annotations

from .pi18 import Pi18
from .pi30 import Pi30

PI30 = Pi30()
PI18 = Pi18()
