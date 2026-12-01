"""INV22: no private string in the repository, checked through keyed digests only (the test holds no plaintext).

The private list (tokens and the private serial) lives outside the repository. The digests below are HMAC-SHA256
under a key derived from that whole list, so they confirm no guess to anyone who does not hold it. The key comes
from PRIVATE_STRINGS_FILE (the private list itself) or PRIVATE_STRINGS_KEY (the key as hex, e.g. a CI secret); without
either, the scan skips.

Every text file is scanned (binary files are skipped by extension):
- tokens: every window that starts and ends on a letter-or-digit boundary, up to the longest token;
- the serial as decimal digits, also with a single separator between digits ("1234 5678 ...");
- the serial as ASCII bytes in hex, packed or as two-digit tokens with optional `0x` / `\\x` and separators;
- the serial as 16-bit registers (high or low byte first) or as bytes: runs of integers (decimal or `0x`), runs
  of bare four-digit hex words, and the consecutive addresses of "address: value" maps (JSON, Python or YAML,
  under any key, in any order).
With PRIVATE_STRINGS_FILE, a copy of the tree is also planted with every token and every encoding of the serial, and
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
    "040700684324a7db77bb6ce647ab2be841e50cb821c13c5a75fc9271aa786848",
    "07406a44e3139411dccff2cbf7a6b93fcbd1b3cb766c89f89262458e64376124",
    "0a338ff4758ca5fe73b2365b4db9b4a50fd7f3f9c82f20091e5cd077ab74af8e",
    "0b752c9ad349ad0020a7aae5ceba85a5e29bba8a1f8e386064f91ec489ec2ed8",
    "0dab671336d3b2f40ef44a37652fc138df1d703877dd9d2aea9cc00cb446a709",
    "0e4c2631f648f16793644120bf29491a8323b286317db8f50feeda90d54b3b97",
    "119504290ef94527d61c62cfb2184407364b8b1496e5390dba792c9e3e02b81d",
    "1ecb3386b5f6bd12d79303e77c60812f8406a687ca77fcce1a433f92624e0d29",
    "2213bd662c6feb2a9c05881fae74f3dde4f0a95245a8f90fee91821c36a135d8",
    "2519d20fb2403d6c63367cf6c0a8d7202c66adad63d13b350cda39d3f18066ec",
    "2a57333c2b3595e69256c384b66d698fe7446e091a15516e8ff78e7a2471e41b",
    "2f60848a6c4966663a40d68fbe346e602f26a4db1581080e1c91a5ba9d86dacf",
    "3b7c1da177cb8b391f210c383d7ade53adc4c17e7bd11e649ffff5f69f718724",
    "3f96ac89940366eb603ae096504212a153fa73652071e3a87ad55d82415df871",
    "479c7eca4183ac0584e3c0f4b7aeccacedf8c65fe98fb5f72094adf9765f9dd3",
    "4cbda9a51c776a2f5cff864af6d71462cb78a9cb8450c9faff9cf9a660e92bcd",
    "4d54694fc272915a4c62f47a1129bfd8f36fc5685efb3afa2251b14a82ad85b7",
    "50f5f2d95d9dfbe4fbe309b121ffc9665c101cf7a57319e202960a134a2c212c",
    "5200f7573929db5539e1d79980a7061a1318a4d8071a7f77432177f5c674a02d",
    "5a48e3778fef6b8975a8f2dcd9d6406b6fb8fc1f8865b10d9916a82aeac83ae0",
    "62e14b09f090f2f08d6f81f42599c6c5df53c5d9928b4e1035f22b6c6ec0de39",
    "6648101259b036274579d99fd950750c56df172daba5b42b5f673475007cfcca",
    "6848d114b893621da875384876af9f05bf4c122894f4c66bc45725e3a7763e37",
    "694db1f5b73426cb24c35fd14f3edccbb76a6e928b9757a56d91f4fbe1c37ad5",
    "6d296dcd66cc58ab926e86d54ba22fc359775fe3cd1d1b252809d5d26400f084",
    "6eefbe4f86c2d425fe7895d5d600073546652357fc0811c0fb01c2d1db57f2d9",
    "767b5cc7b55159972ab651d26c23010bff09e41e25f597545f001cc4a851f390",
    "78cde947c3877524c8a503442592acef8eb5748218ebe2e5d018d2350b80edaa",
    "7f0dc6246016b4bcab1ffda2e4b29cee7325b2330684cf39e434fb3e91a99d8d",
    "80274f4b5e35656a163a98c7067a32df830e6a301daef2385210bc16f8416e1f",
    "86e7777467d68371ed344c668586390905c66090cfd00871c0fcd87b32608470",
    "8ee30baddd8cb2d7c6cebd3a9dc6c51ddbeec77c90983885f49edecf971040c9",
    "93f264f464163dd07f0026a27e969c1da8f559606c401f17dbd69692892604af",
    "994414c41e1fd76689ab34cd88d6b91eb71183018433da450a317a1e5f03b68b",
    "9d8365a198f408e3add50ba2310d2717bdf581e71bb0e6eadbb66daf3f82f5b3",
    "a0f4643f05de702b3da0007f921e30638df625ac9b06ae9ff769b47613da544a",
    "a526d32e3a6d60c4cfe4579497c06ed25d3632e55c2af7cf0515a9a4aa147763",
    "a90080dfbbfa13e80bc180f409c82b76fbb672963ef04a1d45ec537f5c436edf",
    "ab13d94a7cb7594dd5e5ac7ab7d179259d4c3986ad00cb55bfd398e20eecb87e",
    "abb1b1341131db9d4b1640025d9d739a3dc86bf57a4f58b2952fc08e9b017d63",
    "ac559b0ed78bddfdbfa4b81cbf5dd8dd5f3df20ab75c635d3f73ca790e1e292b",
    "b2966e0de4f967e8ee734307c647766124780b6fa2077729ce3feb671f82b008",
    "b9ee53ce7afade981acdd5961a4835f63bc17d1d19c1e55b79744c0ec8ed3d12",
    "bf3a78064eb125a0cfb4e910762328d83733efb9a47d9acbdad9e8a9a3757f49",
    "c5f6d47b452589b0d6662e9cdd6109eede4e42f127c7339e2d7e10e21482a2f0",
    "c77053e753770671799ef7e00db82014f32e1d0986e6d21e2847734eb409648c",
    "cd95721ff19397db76a800aa56340fad87d52c8a7096f4b306cc131a9fad001c",
    "d732f8fcf17fcf94be14229b805bf35448213ef2155c1bd3a4f5719c76f0f577",
    "d7629d45d0cd3c48b9dbdaa16c66e502c5b3ec59216dc75a0788d3c1c253107d",
    "db0011efd895329460489cdf4ab78070bd0aa22516008db77380f3112dd42098",
    "eb0d789837701cd421c8a9435853c44ba794c8c820064177307b84b24620f955",
    "f0d90a29de1bae96cb0301eac76cd3fb63590a9445d8a5e81fd27f4280ae5059",
    "f506b46c5bce1247b4fd3c5647b8c714997643403e911a0135ee5a6e91828d2b",
    "f5a4fa8596770db1829f0ed6ced82d7f9a431955f4f92939cc216c2f739363fb",
    "f9a7deca083130180dbc70e891195027f7f111b6082575a4404c1580811996b3",
})
KEY_CHECK_TEXT = "key check"          # a fixed text whose digest tells a wrong key from a right one
KEY_CHECK = "933c8399a9d38c24056e2d48efa5a523059e9832334b104b13099db2407cc2f7"
SERIAL_DIGEST = "07e292f3492e553168337f3a45fb21ce4f2a73201c66aae10558b0963bad6908"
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
    return hashlib.sha256(f"hybrid-inverter private strings\n{listed}\n{serial}".encode()).digest()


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
    """True when the bytes hold the private serial."""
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
    """The kinds of private string in a text: token, serial."""
    low = text.lower()
    kinds = ["token"] if any(mac(key, window) in DIGESTS for window in windows(low)) else []
    return kinds + (["serial"] if any(serial_in(key, data) for data in decodings(low)) else [])


def findings(key: bytes, root: Path, paths: Iterable[Path] | None = None) -> list[str]:
    """`<path>: <kind>` for every private string under `root`; never the string itself."""
    found = []
    for path in walk(root) if paths is None else paths:
        if path.suffix.lower() in BINARY_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        found += [f"{path.relative_to(root).as_posix()}: {kind}" for kind in text_findings(key, text)]
    return found


def read_private(path: str | Path) -> tuple[list[str], str]:
    """The tokens and the serial of the private list file: its fenced blocks `private-strings` and `private-serial`."""
    text = Path(path).read_text(encoding="utf-8")

    def block(name: str) -> list[str]:
        """The lines of the fenced block `name`."""
        match = re.search(rf"```{name}\n(.*?)\n```", text, re.S)
        assert match, f"{path} has no {name} block"
        return [line.strip() for line in match.group(1).splitlines() if line.strip()]

    return block("private-strings"), block("private-serial")[0]


@pytest.fixture(scope="module")
def private() -> tuple[list[str], str] | None:
    """The private plaintext list and the private serial, from PRIVATE_STRINGS_FILE; None when it is not set."""
    path = os.environ.get("PRIVATE_STRINGS_FILE")
    return read_private(path) if path else None


@pytest.fixture(scope="module")
def key(private: tuple[list[str], str] | None) -> bytes:
    """The HMAC key: derived from PRIVATE_STRINGS_FILE, else PRIVATE_STRINGS_KEY; the scan skips without either."""
    if private is not None:
        return derive_key(*private)
    if hex_key := os.environ.get("PRIVATE_STRINGS_KEY"):
        return bytes.fromhex(hex_key)
    pytest.skip("neither PRIVATE_STRINGS_FILE nor PRIVATE_STRINGS_KEY is set: the digests are keyed by the private list")


@pytest.fixture(scope="module")
def plaintext(private: tuple[list[str], str] | None) -> tuple[list[str], str]:
    """The private list, for the cases that need its plaintext."""
    if private is None:
        pytest.skip("PRIVATE_STRINGS_FILE is not set: the plaintext list is private")
    return private


def test_no_private_strings(key: bytes) -> None:
    """No file of the repository holds a private string, the private serial or an encoding of it."""
    found = findings(key, ROOT)
    assert not found, "\n".join(found)


def test_private_list_matches_digests(plaintext: tuple[list[str], str], key: bytes) -> None:
    """The digests here are exactly those of the private list (a failure prints the table to paste)."""
    tokens, serial = plaintext
    lengths = [len(normalize(token)) for token in tokens]
    digests = {mac(key, normalize(token)) for token in tokens}
    table = ("DIGESTS = frozenset({\n" + "".join(f'    "{digest}",\n' for digest in sorted(digests)) + "})\n"
             f'SERIAL_DIGEST = "07e292f3492e553168337f3a45fb21ce4f2a73201c66aae10558b0963bad6908"\nMIN_TOKEN, MAX_TOKEN = {min(lengths)}, {max(lengths)}\n')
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


def test_key_matches_digests(key: bytes) -> None:
    """The key (a CI secret as hex, or the list) is the one the digests were made with; else the scan would pass blind."""
    assert mac(key, KEY_CHECK_TEXT) == KEY_CHECK, "PRIVATE_STRINGS_KEY does not match the digests of this file"
