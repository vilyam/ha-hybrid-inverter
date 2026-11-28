"""tools/gen_brand_icons.py: deterministic RGBA PNGs from the standard library, and a --check that sees any change."""
from __future__ import annotations

import ast
import importlib.util
import math
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "gen_brand_icons.py"
BRAND = Path("custom_components") / "hybrid_inverter" / "brand"
SIZES = {"icon.png": 256, "icon@2x.png": 512}


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("brand_icons_tool", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_png(data: bytes) -> tuple[dict[str, int], bytes]:
    """A reader written from the PNG specification: the header fields and the inflated image; asserts every CRC."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    at, chunks = 8, []
    while at < len(data):
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        body = data[at + 8:at + 8 + length]
        assert struct.unpack(">I", data[at + 8 + length:at + 12 + length])[0] == zlib.crc32(kind + body), kind
        chunks.append((kind, body))
        at += 12 + length
    assert [kind for kind, _ in chunks][0] == b"IHDR" and chunks[-1] == (b"IEND", b"")
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", chunks[0][1])
    header = {"width": width, "height": height, "depth": depth, "color": color, "compression": compression,
              "filter": filtering, "interlace": interlace}
    return header, zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"))


@pytest.mark.parametrize("name", sorted(SIZES))
def test_the_committed_icons_are_rgba_pngs_of_their_size(name: str) -> None:
    """Signature, IHDR (256 or 512 square, 8-bit RGBA), valid CRCs, and one filtered scanline per row."""
    size = SIZES[name]
    header, raw = read_png((ROOT / BRAND / name).read_bytes())
    assert header == {"width": size, "height": size, "depth": 8, "color": 6, "compression": 0, "filter": 0,
                      "interlace": 0}
    assert len(raw) == size * (1 + 4 * size)
    rows = [raw[row * (1 + 4 * size):(row + 1) * (1 + 4 * size)] for row in range(size)]
    assert all(line[0] <= 4 for line in rows)
    assert rows[0][1:5] == b"\0\0\0\0" and rows[size // 2][1 + 4 * (size // 2) + 3] == 255   # clear corner, opaque body


def test_two_runs_give_identical_bytes() -> None:
    """The drawing and the encoding are deterministic."""
    tool = load()
    first, second = tool.png(256, tool.scanlines(256)), tool.png(256, tool.scanlines(256))
    assert first == second
    assert read_png(first)[1] == tool.scanlines(256)


def test_the_sine_needs_no_libm() -> None:
    """The drawing's sine polynomial follows math.sin closely (it replaces it so pixels match on every platform)."""
    tool = load()
    assert max(abs(tool._sin(k / 50) - math.sin(k / 50)) for k in range(-400, 400)) < 1e-5


def _copy(tmp_path: Path) -> Path:
    tree = tmp_path / "repo"
    (tree / "tools").mkdir(parents=True)
    shutil.copy2(TOOL, tree / "tools" / TOOL.name)
    shutil.copytree(ROOT / BRAND, tree / BRAND)
    return tree


def _check(tree: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(tree / "tools" / TOOL.name), "--check"], cwd=tree,
                          capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                          timeout=300, check=False)


@pytest.fixture(scope="module")
def drawn() -> tuple[ModuleType, bytes]:
    """The tool and its drawing of the 256-pixel icon (drawn once: a drawing takes a second or two)."""
    tool = load()
    return tool, tool.scanlines(256)


@pytest.mark.parametrize("where", ["header", "image", "end"])
def test_a_one_byte_change_makes_the_committed_icon_stale(drawn: tuple[ModuleType, bytes], where: str) -> None:
    """--check compares the decoded pixels: the committed icon decodes to the drawing, and one changed byte (in IHDR,
    in IDAT, in the final CRC) does not decode."""
    tool, raw = drawn
    data = bytearray((ROOT / BRAND / "icon.png").read_bytes())
    assert tool.decode(bytes(data)) == (256, 256, raw)
    data[{"header": 20, "image": len(data) // 2, "end": len(data) - 1}[where]] ^= 0x01
    with pytest.raises(ValueError):
        tool.decode(bytes(data))


def test_check_names_the_stale_icon_and_exits_1(tmp_path: Path) -> None:
    """The command itself, on a copy with one changed byte (the committed tree passes in tests/static)."""
    tree = _copy(tmp_path)
    path = tree / BRAND / "icon.png"
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0x01
    path.write_bytes(bytes(data))
    result = _check(tree)
    assert result.returncode == 1 and "brand/icon.png" in result.stdout


def test_the_tool_imports_only_the_standard_library() -> None:
    """No third-party module draws or encodes the icons."""
    imported = set()
    for node in ast.walk(ast.parse(TOOL.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported and imported <= set(sys.stdlib_module_names)
