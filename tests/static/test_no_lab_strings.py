"""INV22: no lab string in the repository, checked through keyed digests only (the test holds no plaintext).

The private list (tokens and the lab serial) lives outside the repository. The digests below are HMAC-SHA256
under a key derived from that whole list, so they confirm no guess to anyone who does not hold it. The key comes
from LAB_STRINGS_FILE (the private list itself) or LAB_STRINGS_KEY (the key as hex, e.g. a CI secret); without
either, the scan skips.

Every text file is scanned (binary files are skipped by extension):
- tokens: every window that starts and ends on a letter-or-digit boundary, up to the longest token;
- the serial as decimal digits, also with a single separator between digits ("1234 5678 ...");
- the serial as ASCII bytes in hex, packed or as two-digit tokens with optional `0x` / `\\x` and separators;
- the serial as 16-bit registers (high or low byte first) or as bytes: runs of integers (decimal or `0x`), runs
  of bare four-digit hex words, and the consecutive addresses of "address: value" maps (JSON, Python or YAML,
  under any key, in any order).
With LAB_STRINGS_FILE, a copy of the tree is also planted with every token and every encoding of the serial, and
exactly the planted files must be found.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

from custom_components.hybrid_inverter.core.canon import SERIAL
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg, ascii_words
from tests.support.fixtures import shipped_catalogue

from . import ROOT, SKIP_DIRS, walk

DIGESTS = frozenset({
    "0244710000e16e4ccd2be44c0b3623da0c1109570b1aa4e477d9b65e1791f46b",
    "070e82497daea4146e2727fe537603400cac7f16ab75b6e7a2f76ab9f149efda",
    "0b16c0f4211f4c30596e5794abe4f2b77c6bb3a89a75038642f64d0daeba32a0",
    "170d709f5121ccc3521a7ccde52015371b26834a01139dcc1ba4b4866cfc9e08",
    "1eae6d05007fd26ac4d995f26c96309a3603f7f7c5c14fa99c374a7594f5d28d",
    "1f803ab198426fdfd8966859c739b56545ba322024ea4d8a4c1801093b4894dd",
    "260ebc7fed72973c04a4700c2df48eacd8f5c7beb07b32da9016d2d3dae97ae1",
    "27aa87f6085646ff6ae904774c52ae4976f9fc64f4ff22b25d09d2972fb75658",
    "28f34aeee811623b036c5bc50453dc2c7c9414d4b9b53ccbfc2889923c5fc0ae",
    "2dc6648e8a5c07b8fbb6395d4ecad6d7ae3d29e2544aad224e777187b9b32fb9",
    "2dd8a1a50c3d4fc1f1de003f5f777e869a1f3912ca557002880a09ac4e6d0fef",
    "37fdd7cd70c93829ecdc949c9cd5974bfb954214e44fdc73ae176e7fe4a3cf53",
    "3ab8ae0ed0689e52c7935281e0a84a8cbd9d49a5ddb3fd34862fa4ba9bc605d6",
    "3d31980393e3cf123cff424b2b2764e3d345b656c22856dbbd212af306b1d829",
    "407d8bcd4094e3b3ee0b8004fa46817b829f02a3787414e31415aa06b6ba7072",
    "4c8c3b563ab870c2cc890ca34bfc11e0db5e4aca4183c3016cccb1f797980a88",
    "4d449b70031ce602c9ec0f5afad011ab174ca8dd5ba83671df9f14eb3cdd5292",
    "50e316cfab71bb6c11e2e6f5fffe00885d3f89bb6dab99c193f24be64b932eb7",
    "63713e655c705fc33fd386b391775f059b62aa841dc4240fc52d120da06b09d5",
    "65d0eb62080658b6a489fddd897b0936be7a37a8e1a87ec8125a1afb69e90d07",
    "6690010d3da8c78331ed1891ed517479d74a7fbee69c888c2ba970f903921723",
    "67a45452b3cd27840ba08ff1688d99f7c7551d2b3fd0d43895f5c0f8b7605ca7",
    "67c401ebdd37b25521937fff5b7c1391c85c7285804ca6b2d12f5b58e649ab63",
    "6b46fc9b7a7868c8fd1d83a7b8aba61cb97fc01ff6e1c828e13e9dba0abcf9e9",
    "712b657ea7750d4b191ecbcd5be73fc882c96646d26f67262f52ad6faa09dd92",
    "71645ae57386746148c324f080f092d21dd269c7fc8790517de8cd4b0f68283d",
    "7436860cb4fcaeaa5d03cc207575f4080170d8e1b5b0d9f0e956ceb4c90bee52",
    "7721684c8aa2309928fa28472ac8665a02ea508257e5e1f0d3fd91a4e76f2e53",
    "7891f15ea18d77cb9aef307b8c3b0208cf2ed7721b89172ba7dd4421d1235937",
    "7c86a715d151adc0e5c227b0433b8c1dfa39d490bd76e6b3b66bf687b0d1f75c",
    "7df5351ca81071a5293b08c3c900c4b3237ef654db679442510262adc39669dc",
    "86d41a21fa900c7b5e9157c659876537cbd4766f8e1464f77ac72b13c1d4df19",
    "8e20356ce07c0d5028f0a95b530eaaf315ff49cd4b39b9db48c75dee68bf3dd8",
    "8f808e1c9824b6ebcfec34adf816db6a07169ac2906526bec286bd2272e3dd02",
    "8fc7e7c78d489a657212313b4a29f63da810882a6263c51cb1d305941c32061b",
    "96e42b870e98b03e6b35eba0e3044c0fece32dbebee8720925c23a3d5297126b",
    "9c3f674388461c5ff74d8606766f495155da59ffafa55ba982484fd169d021c2",
    "a816d60f55e504ec9a551d5180f81c7f7e2cee5ac79531105dbb6c95a3848068",
    "b866ad43cef0e5dacb6f02872e9a0abeea0554c513eebe768312019cfe4cb940",
    "bc3157d6228c27e5e25cb45f49165b6922b273158c5db9a8de01cf4735a5f280",
    "cd4cc67a6d02000fafec0a31984066a0c4953b3f0ed0abdc9f474229c49170f7",
    "cd7e86851b70445b2429d193623a8b20816b7cce7f1b5e7420fb75c8520b9733",
    "cef68facb8ac1557ebe2f0d8ea8a1a3e9f57b28f0a47b609b90697dbdde37d1a",
    "d8593e4abcfb1d8359c363f2cbc5142eb010679994cffa32fba268cf568c70ab",
    "da71f8909bb32f6801daa1beb0ed806ffce9055f26cdcbaa9839f7aa585528f4",
    "deebb525919ea5562d62b1efea0660d9201f85dcc351c86113d6432f8e061033",
    "e007505f8887c50bc7b30870dfdbcf7a7d5c9cda14db2927388b8eeb2c579996",
    "e5986364f6e65aeb08dc13aa6e372ab5b4a8bb8e506c502ee58c50f5cf6eb337",
    "e6f5a8803876f9c001184513b54ee12b0740bfaa0042f20262296751dcde5060",
    "eced79be68d47a51328605e3d7595110f186ad9e2fd7165dedbcc14b9f2442f2",
    "f06a77c78785530145c28a28f84241d42d4cb772af7a6b2549c904c05ee43f1d",
    "f399f16f8c31e6cc9d4093a121b190bbb1fd4cd2e18d768e5f7d4385c07d0bec",
    "f97fa22aebdc4f7c7c6909451558a4a59a6e75bf4ed36c5f3aa0c9619f24f0b3",
    "fbf2815c8400c3ce840cd95bc1aef10c9b46647405700cbcd18c2f558283cf76",
    "fff270706fc3220bca1988b1ec19e2e505c79a21ecbba4937c2e1337022a25ca",
})
SERIAL_DIGEST = "7685347fb52c2661308c4fe44a67d43604b0fad93632de5849a824ff4fad515e"
MIN_TOKEN, MAX_TOKEN = 3, 36          # the shortest and the longest token of the private list
SERIAL_LENGTH = 14
SERIAL_WORDS = -(-SERIAL_LENGTH // 2)
BINARY_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".zip", ".gz", ".whl", ".pyc", ".so"})
WORD = re.compile(r"[^\W_]+")
DIGITS = re.compile(r"[0-9](?:[ ._-]?[0-9])+")
SEPARATOR = re.compile(r"[ ._-]")
PACKED_HEX = re.compile(r"[0-9a-f]{%d,}" % (2 * SERIAL_LENGTH))
HEX_BYTES = re.compile(r"(?:(?:0x|\\x)?[0-9a-f]{2}(?![0-9a-f])[ ,:_-]{0,2}){%d,}" % SERIAL_LENGTH)
HEX_BYTE = re.compile(r"(?:0x|\\x)?([0-9a-f]{2})(?![0-9a-f])")
HEX_WORDS = re.compile(r"(?:(?<![0-9a-fx])[0-9a-f]{4}(?![0-9a-f])[ ,:_-]{0,2}){%d,}" % SERIAL_WORDS)
INTEGER = re.compile(r"0x[0-9a-f]+|[0-9]+")
PAIR = re.compile(r"(0x[0-9a-f]+|[0-9]+)[\"']?\s*[:=]\s*(0x[0-9a-f]+|[0-9]+)")
ASCII_DIGITS = re.compile(rb"[0-9]{%d,}" % SERIAL_LENGTH)


def normalize(token: str) -> str:
    """Lower-case a token and strip its leading and trailing characters that are not letters or digits."""
    token = token.strip().lower()
    start, end = 0, len(token)
    while start < end and not token[start].isalnum():
        start += 1
    while end > start and not token[end - 1].isalnum():
        end -= 1
    return token[start:end]


def derive_key(tokens: Iterable[str], serial: str) -> bytes:
    """The HMAC key: SHA-256 of the whole private list, so only its holder can compute or confirm a digest."""
    listed = "\n".join(sorted({normalize(token) for token in tokens}))
    return hashlib.sha256(f"hybrid-inverter lab strings\n{listed}\n{serial}".encode()).digest()


def mac(key: bytes, text: str) -> str:
    """The keyed digest of a text."""
    return hmac.digest(key, text.encode("utf-8"), "sha256").hex()


def _int(token: str) -> int:
    return int(token, 16) if token.startswith("0x") else int(token)


def _registers(values: list[int]) -> Iterator[bytes]:
    """Register values as bytes, high byte first and low byte first; a value outside 16 bits breaks the run."""
    for order in ("big", "little"):
        yield b"".join(v.to_bytes(2, order) if 0 <= v <= 0xFFFF else b"\0\0" for v in values)


def _bytes(values: list[int]) -> bytes:
    """Values as bytes; a value outside 8 bits breaks the run."""
    return bytes(v if 0 <= v <= 0xFF else 0 for v in values)


def _runs(mapping: dict[int, int]) -> Iterator[list[int]]:
    """The values of each run of consecutive addresses, in address order."""
    run: list[int] = []
    previous = None
    for address in sorted(mapping):
        if previous is not None and address != previous + 1:
            yield run
            run = []
        run.append(mapping[address])
        previous = address
    if run:
        yield run


def decodings(low: str) -> Iterator[bytes]:
    """Every byte string in which a lower-cased text may carry the serial."""
    yield b"|".join(SEPARATOR.sub("", run).encode() for run in DIGITS.findall(low))
    for run in PACKED_HEX.findall(low):
        for offset in (0, 1):
            even = run[offset:][: (len(run) - offset) // 2 * 2]
            yield bytes.fromhex(even)
    for run in HEX_BYTES.findall(low):
        yield bytes.fromhex("".join(HEX_BYTE.findall(run)))
    for run in HEX_WORDS.findall(low):
        yield from _registers([int(word, 16) for word in re.findall(r"[0-9a-f]{4}", run)])
    numbers = [_int(token) for token in INTEGER.findall(low)]
    yield from _registers(numbers)
    yield _bytes(numbers)
    pairs: dict[int, int] = {}                  # "address: value" maps (JSON, Python, YAML), in any order
    for address, value in PAIR.findall(low):
        if _int(address) in pairs:              # an address again: a new map starts
            yield from (data for run in _runs(pairs) for data in _registers(run))
            pairs = {}
        pairs[_int(address)] = _int(value)
    yield from (data for run in _runs(pairs) for data in _registers(run))


def serial_in(key: bytes, data: bytes) -> bool:
    """True when the bytes hold the lab serial."""
    return any(mac(key, run[i:i + SERIAL_LENGTH].decode()) == SERIAL_DIGEST
               for run in ASCII_DIGITS.findall(data) for i in range(len(run) - SERIAL_LENGTH + 1))


def windows(low: str) -> Iterator[str]:
    """Every window of a lower-cased text that starts and ends on a word boundary and fits a token's length."""
    words = [(match.start(), match.end()) for match in WORD.finditer(low)]
    for i, (start, _) in enumerate(words):
        for _, end in words[i:i + MAX_TOKEN]:
            if end - start > MAX_TOKEN:
                break
            if end - start >= MIN_TOKEN:
                yield low[start:end]


def text_findings(key: bytes, text: str) -> list[str]:
    """The kinds of lab string in a text: token, serial."""
    low = text.lower()
    kinds = ["token"] if any(mac(key, window) in DIGESTS for window in windows(low)) else []
    return kinds + (["serial"] if any(serial_in(key, data) for data in decodings(low)) else [])


def findings(key: bytes, root: Path, paths: Iterable[Path] | None = None) -> list[str]:
    """`<path>: <kind>` for every lab string under `root`; never the string itself."""
    found = []
    for path in walk(root) if paths is None else paths:
        if path.suffix.lower() in BINARY_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        found += [f"{path.relative_to(root).as_posix()}: {kind}" for kind in text_findings(key, text)]
    return found


@pytest.fixture(scope="module")
def private() -> tuple[list[str], str] | None:
    """The private plaintext list and the lab serial, from LAB_STRINGS_FILE; None when it is not set."""
    if not (path := os.environ.get("LAB_STRINGS_FILE")):
        return None
    text = Path(path).read_text(encoding="utf-8")

    def block(name: str) -> list[str]:
        """The lines of the fenced block `name`."""
        match = re.search(rf"```{name}\n(.*?)\n```", text, re.S)
        assert match, f"LAB_STRINGS_FILE has no {name} block"
        return [line.strip() for line in match.group(1).splitlines() if line.strip()]

    return block("lab-strings"), block("lab-serial")[0]


@pytest.fixture(scope="module")
def key(private: tuple[list[str], str] | None) -> bytes:
    """The HMAC key: derived from LAB_STRINGS_FILE, else LAB_STRINGS_KEY; the scan skips without either."""
    if private is not None:
        return derive_key(*private)
    if hex_key := os.environ.get("LAB_STRINGS_KEY"):
        return bytes.fromhex(hex_key)
    pytest.skip("neither LAB_STRINGS_FILE nor LAB_STRINGS_KEY is set: the digests are keyed by the private list")


@pytest.fixture(scope="module")
def plaintext(private: tuple[list[str], str] | None) -> tuple[list[str], str]:
    """The private list, for the cases that need its plaintext."""
    if private is None:
        pytest.skip("LAB_STRINGS_FILE is not set: the plaintext list is private")
    return private


def test_no_lab_strings(key: bytes) -> None:
    """No file of the repository holds a lab string, the lab serial or an encoding of it."""
    found = findings(key, ROOT)
    assert not found, "\n".join(found)


def test_private_list_matches_digests(plaintext: tuple[list[str], str], key: bytes) -> None:
    """The digests here are exactly those of the private list (a failure prints the table to paste)."""
    tokens, serial = plaintext
    lengths = [len(normalize(token)) for token in tokens]
    digests = {mac(key, normalize(token)) for token in tokens}
    table = ("DIGESTS = frozenset({\n" + "".join(f'    "{digest}",\n' for digest in sorted(digests)) + "})\n"
             f'SERIAL_DIGEST = "{mac(key, serial)}"\nMIN_TOKEN, MAX_TOKEN = {min(lengths)}, {max(lengths)}\n')
    assert (digests, mac(key, serial), (min(lengths), max(lengths)), len(serial)) == (
        set(DIGESTS), SERIAL_DIGEST, (MIN_TOKEN, MAX_TOKEN), SERIAL_LENGTH), table


def test_every_plant_is_found(plaintext: tuple[list[str], str], key: bytes, tmp_path: Path) -> None:
    """On a copy of the tree, every planted token and every encoding of the serial is found, and nothing else."""
    tokens, serial = plaintext
    tree = tmp_path / "tree"
    shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(*SKIP_DIRS))
    planted = set()

    def plant(relative: str, text: str) -> None:
        """Write a planted file into the copy."""
        (tree / relative).parent.mkdir(parents=True, exist_ok=True)
        (tree / relative).write_text(text, encoding="utf-8")
        planted.add(relative)

    regs = list(ascii_words(serial, SERIAL_WORDS))
    swapped = [(reg & 0xFF) << 8 | reg >> 8 for reg in regs]
    raw = serial.encode("ascii")
    for index, token in enumerate(tokens):
        plant(f"docs/plant_{index}.md", f"See ({token.upper()}), then go on.\n")
    plant("docs/plant_serial.md", f"Serial number: SN{serial}X\n")
    plant("docs/plant_serial_grouped.md", "Serial: " + " ".join(serial[i:i + 4] for i in range(0, len(serial), 4)))
    plant("docs/plant_serial_hex.md", f"payload {raw.hex()} end\n")
    plant("docs/plant_serial_hex_bytes.md", "frame 01 03 18 " + " ".join(f"{b:02X}" for b in raw) + "\n")
    plant("tools/plant_serial_escaped.py", "FRAME = b'" + "".join(f"\\x{b:02x}" for b in raw) + "'\n")
    plant("tools/plant_serial_bytes.py", f"FRAME = {list(raw)}\n")
    plant("tools/plant_registers.py", f"REGS = {regs}\n")
    plant("tools/plant_registers_hex.py", "REGS = [%s]\n" % ", ".join(f"0x{reg:04X}" for reg in regs))
    plant("tools/plant_registers_swapped.py", f"REGS = {swapped}\n")
    plant("docs/plant_registers_words.md", "dump: " + " ".join(f"{reg:04x}" for reg in regs) + "\n")
    # the serials read from registers; a text fixture holds its serial as plain text, which the plants above cover
    serials = {fid: at for fid, f in shipped_catalogue().families.items()
               if isinstance(at := f.identity.fields[SERIAL].at, Reg)}
    first = min(at.address for at in serials.values() if at.address)          # an address that is no index
    plant("tools/plant_register_dict.py", "IMAGE = {%s}\n" % ", ".join(f"{first + i}: {r}" for i, r in enumerate(regs)))
    for family, at in serials.items():
        if len(serial) > 2 * at.words:             # a serial field too short for the serial cannot leak it
            continue
        holding = {str(at.address + i): reg for i, reg in enumerate(ascii_words(serial, at.words))}
        plant(f"tests/fixtures/plant_{family}.json", json.dumps({"holding": holding}))
        plant(f"tests/fixtures/plant_{family}_input.json", json.dumps({"input": holding, "about": "a dump"}))
    plant("tests/fixtures/plant_nested.json", json.dumps(
        {"units": [{"registers": {str(1000 + i): reg for i, reg in enumerate(swapped)}}]}, indent=1))
    found = {line.rsplit(": ", 1)[0] for line in findings(key, tree)}
    assert found == planted, sorted(found ^ planted)
