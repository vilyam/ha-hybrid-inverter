"""Draw the brand icons, an inverter box with a battery and a sine wave, with the standard library only.

Usage: python tools/gen_brand_icons.py [--check]

Writes custom_components/hybrid_inverter/brand/icon.png (256x256) and icon@2x.png (512x512): 8-bit RGBA, a
rounded square on a transparent background. Every pixel is plain arithmetic and square roots (the sine is a
polynomial), so the image is the same on every platform. --check exits 1 unless each committed file is a PNG with
valid chunk CRCs and exactly these pixels; it compares the decoded image, because two zlib builds may compress the
same pixels into different bytes.
"""
from __future__ import annotations

import argparse
import math
import struct
import sys
import zlib
from collections.abc import Callable
from pathlib import Path

BRAND = Path(__file__).resolve().parents[1] / "custom_components" / "hybrid_inverter" / "brand"
ICONS = {"icon.png": 256, "icon@2x.png": 512}
SIGNATURE = b"\x89PNG\r\n\x1a\n"
_HEADER = (8, 6, 0, 0, 0)                       # bit depth 8, RGBA, deflate, adaptive filtering, no interlace

type Color = tuple[float, float, float]
type Distance = Callable[[float, float], float]  # a signed distance in icon units (1 = the icon's width)

_TOP, _BOTTOM = (0.18, 0.55, 0.85), (0.08, 0.33, 0.65)   # the box: a blue gradient
_WHITE, _AMBER = (1.0, 1.0, 1.0), (1.0, 0.78, 0.24)
_PI = math.pi


def _sin(t: float) -> float:
    """sin(t) as a polynomial (error below 4e-6): plain IEEE arithmetic gives the same bits on every platform."""
    t -= 2 * _PI * math.floor((t + _PI) / (2 * _PI))
    sign = -1.0 if t < 0 else 1.0
    t = min(abs(t), _PI - abs(t))
    t2 = t * t
    return sign * t * (1 - t2 / 6 * (1 - t2 / 20 * (1 - t2 / 42 * (1 - t2 / 72))))


def _box(cx: float, cy: float, hx: float, hy: float, r: float) -> Distance:
    """A rounded rectangle: centre, half sizes and corner radius."""
    def distance(x: float, y: float) -> float:
        qx, qy = abs(x - cx) - hx + r, abs(y - cy) - hy + r
        ox, oy = max(qx, 0.0), max(qy, 0.0)
        return math.sqrt(ox * ox + oy * oy) + min(max(qx, qy), 0.0) - r
    return distance


def _stroke(shape: Distance, half_width: float) -> Distance:
    """The outline of a shape."""
    return lambda x, y: abs(shape(x, y)) - half_width


def _segment(ax: float, ay: float, bx: float, by: float, half_width: float) -> Distance:
    """A line from a to b with round ends."""
    dx, dy = bx - ax, by - ay
    def distance(x: float, y: float) -> float:
        t = min(max(((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy), 0.0), 1.0)
        ex, ey = x - ax - t * dx, y - ay - t * dy
        return math.sqrt(ex * ex + ey * ey) - half_width
    return distance


def _wave(x0: float, length: float, cy: float, amplitude: float, half_width: float) -> Distance:
    """One period of a sine from (x0, cy), drawn as a line with round ends (y grows downwards)."""
    k, x1 = 2 * _PI / length, x0 + length
    end_slope = -amplitude * k                     # dy/dx at both ends of a whole period
    def distance(x: float, y: float) -> float:
        for ex, ahead in ((x0, -1.0), (x1, 1.0)):    # past an end along the curve: the round cap
            if ((x - ex) + end_slope * (y - cy)) * ahead > 0:
                return math.sqrt((x - ex) * (x - ex) + (y - cy) * (y - cy)) - half_width
        on = min(max(x, x0), x1)
        slope = -amplitude * k * _sin(k * (on - x0) + _PI / 2)
        dy = y - (cy - amplitude * _sin(k * (on - x0))) - slope * (x - on)    # to the tangent at `on`
        return abs(dy) / math.sqrt(1 + slope * slope) - half_width
    return distance


_BODY = _box(0.5, 0.5, 0.44, 0.44, 0.19)
# (shape, colour, opacity) drawn over the box in order: the diagonal of the converter symbol, the battery on the
# direct-current side (outline, terminal, charge) and the sine on the alternating-current side
_MARKS: tuple[tuple[Distance, Color, float], ...] = (
    (_segment(0.2, 0.8, 0.8, 0.2, 0.016), _WHITE, 0.6),
    (_stroke(_box(0.335, 0.335, 0.135, 0.085, 0.03), 0.022), _WHITE, 1.0),
    (_box(0.488, 0.335, 0.018, 0.035, 0.008), _WHITE, 1.0),
    (_box(0.306, 0.335, 0.064, 0.043, 0.012), _AMBER, 1.0),
    (_wave(0.52, 0.30, 0.665, 0.07, 0.022), _WHITE, 1.0),
)


def _coverage(distance: float, size: int) -> float:
    """How much of a pixel a shape covers: a one-pixel ramp across its edge."""
    return min(max(0.5 - distance * size, 0.0), 1.0)


def _byte(value: float) -> int:
    return min(max(int(value * 255 + 0.5), 0), 255)


def _pixel(x: float, y: float, size: int) -> bytes:
    """One RGBA pixel: the box, then the marks over it ("over" compositing, premultiplied)."""
    alpha = _coverage(_BODY(x, y), size)
    if alpha == 0.0:
        return b"\0\0\0\0"
    shade = min(max((y - 0.06) / 0.88, 0.0), 1.0)
    rgb = [(top + (bottom - top) * shade) * alpha for top, bottom in zip(_TOP, _BOTTOM)]
    for shape, color, opacity in _MARKS:
        if (cover := _coverage(shape(x, y), size) * opacity) > 0.0:
            rgb = [c * cover + value * (1 - cover) for c, value in zip(color, rgb)]
            alpha = cover + alpha * (1 - cover)
    return bytes((*(_byte(value / alpha) for value in rgb), _byte(alpha)))


def scanlines(size: int) -> bytes:
    """The image as PNG scanlines: a filter byte 0, then the row's RGBA pixels."""
    rows = []
    for row in range(size):
        y = (row + 0.5) / size
        rows.append(b"\0" + b"".join(_pixel((col + 0.5) / size, y, size) for col in range(size)))
    return b"".join(rows)


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(size: int, raw: bytes) -> bytes:
    """An RGBA PNG of `size` x `size` from its scanlines."""
    header = struct.pack(">II5B", size, size, *_HEADER)
    return SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b"")


def decode(data: bytes) -> tuple[int, int, bytes]:
    """(width, height, scanlines) of an 8-bit RGBA PNG; ValueError for anything else or a wrong CRC."""
    if not data.startswith(SIGNATURE):
        raise ValueError("not a PNG signature")
    chunks, at = [], len(SIGNATURE)
    try:
        while at < len(data):
            (length,), kind = struct.unpack(">I", data[at:at + 4]), data[at + 4:at + 8]
            body, (crc,) = data[at + 8:at + 8 + length], struct.unpack(">I", data[at + 8 + length:at + 12 + length])
            if zlib.crc32(kind + body) != crc:
                raise ValueError(f"wrong CRC in the {kind!r} chunk")
            chunks.append((kind, body))
            at += 12 + length
        kinds = [kind for kind, _ in chunks]
        if kinds[0] != b"IHDR" or kinds[-1] != b"IEND" or struct.unpack(">II5B", chunks[0][1])[2:] != _HEADER:
            raise ValueError("not an 8-bit RGBA PNG with IHDR first and IEND last")
        width, height = struct.unpack(">II", chunks[0][1][:8])
        return width, height, zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"))
    except (struct.error, zlib.error, IndexError) as err:
        raise ValueError(f"damaged PNG: {err}") from err


def main(argv: list[str] | None = None) -> int:
    """Write the icons, or with --check compare the committed ones; return 1 when --check finds a difference."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    check = parser.parse_args(argv).check
    stale = []
    for name, size in ICONS.items():
        path, raw = BRAND / name, scanlines(size)
        if check:
            try:
                same = path.is_file() and decode(path.read_bytes()) == (size, size, raw)
            except ValueError:
                same = False
            stale += [] if same else [name]
        elif not path.is_file() or path.read_bytes() != png(size, raw):
            BRAND.mkdir(parents=True, exist_ok=True)
            path.write_bytes(png(size, raw))
            stale.append(name)
    if check and stale:
        print("stale: " + ", ".join(f"brand/{name}" for name in stale) + "\nrun: python tools/gen_brand_icons.py")
        return 1
    print(f"brand icons: {len(stale)} written" if not check else f"brand icons: {len(ICONS)} up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
