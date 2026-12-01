"""The Voltronic dialects' requests, block and locations (DEVELOPING §4.3): a query reads a block, a location reads its
raw from the fields of the query's reply, and a setting's setter writes it; pure.

A reply is the tuple of its fields as text. Reading is total: a field that is missing or does not parse reads None,
never an exception, so one odd field (a «-» where a number belongs) costs its value, not the poll cycle. A location's
document form is one kind of its dialect's grammar (`Kind`, `parse`) and, for a setting, its setter `set`: a format
the raw fills ("POP{:02d}"), or a list with one text per raw (["PDa", "PEa"]).
"""
from __future__ import annotations

import re
from abc import abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, cast

from ...core.effects import Request, Response
from ...core.engine import Block, Location
from ...core.types import is_int

NAK = 1                         # the dialects' one refusal, by the number their families' `exceptions` give it
COMMAND = re.compile(r"[A-Z0-9]+")
_DECIMAL = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")      # PI30's engineering units: «230.0», «02.7», «0014»
_INTEGER = re.compile(r"[+-]?[0-9]+")                   # PI18's fixed units: «2300» is 230.0 V
_CODE = re.compile(r"[0-9]+")
_LENGTH = re.compile(r"[0-9]{2}")
_DIGIT = re.compile(r"[0-9]")
_BITS = re.compile(r"[01]+")

type Fields = tuple[str, ...]
type Setters = str | tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Query(Request):
    """A query without its envelope: «QPIGS», «GS»."""

    command: str


@dataclass(frozen=True, slots=True)
class Setter(Request):
    """A setter's text without its envelope: «POP02», «MCHGC0,060»."""

    text: str


def payload(request: Request) -> str:
    """The text a request carries inside its envelope; TypeError for a request of another engine."""
    match request:
        case Query(command):
            return command
        case Setter(text):
            return text
    raise TypeError(f"no Voltronic request: {request!r}")


def _at(fields: Fields, index: int) -> str | None:
    return fields[index] if index < len(fields) else None


def _number(fields: Fields, index: int, scale: float, decimal: bool) -> int | None:
    """A field as a raw in units of `scale`: a decimal in engineering units divided by the scale and rounded, an
    integer in the dialect's fixed units as it is; None when it is missing or no number of the dialect."""
    found = _at(fields, index) or ""
    if not (_DECIMAL if decimal else _INTEGER).fullmatch(found):
        return None
    return round(Decimal(found) / Decimal(str(scale))) if decimal else int(found)


@dataclass(frozen=True, slots=True)
class Field(Location):
    """Where a value sits in the reply to `command`; `setter` writes a setting there. Each subclass is one kind of the
    grammar: it reads its raw from the reply's fields (`read`) and says how the documentation shows it (`str`)."""

    command: str
    setter: Setters | None = field(default=None, kw_only=True)

    @property
    def text(self) -> bool:
        return False

    @property
    def width(self) -> int:
        return 32

    @abstractmethod
    def read(self, fields: Fields, scale: float) -> int | str | None:
        """The raw in a reply's fields, in units of `scale`; None when a field it needs is missing or does not parse."""

    def write(self, raw: int, scale: float, reply: Response) -> Setter:
        """The setter of `raw`: the format filled with the raw, or the text at the raw's place in the list; ValueError
        without one (V6 holds that a written setting has one for every raw its policy admits). Every setter formats
        the raw as it is, so `scale` and `reply` are not needed."""
        if isinstance(self.setter, str):
            return Setter(self.setter.format(raw))
        if self.setter is None or not 0 <= raw < len(self.setter):
            raise ValueError(f"no setter of {self} for the raw {raw}")
        return Setter(self.setter[raw])


@dataclass(frozen=True, slots=True)
class Num(Field):
    """A number: a decimal in engineering units (`decimal`, PI30), else an integer in fixed units (PI18)."""

    index: int
    decimal: bool

    def read(self, fields: Fields, scale: float) -> int | None:
        return _number(fields, self.index, scale, self.decimal)

    def __str__(self) -> str:
        return f"{self.command} field {self.index}"


@dataclass(frozen=True, slots=True)
class Diff(Field):
    """One number of a reply minus another: a charging and a discharging current as one signed current."""

    plus: int
    minus: int
    decimal: bool

    def read(self, fields: Fields, scale: float) -> int | None:
        plus, minus = (_number(fields, index, scale, self.decimal) for index in (self.plus, self.minus))
        return None if plus is None or minus is None else plus - minus

    def __str__(self) -> str:
        return f"{self.command} field {self.plus} minus field {self.minus}"


@dataclass(frozen=True, slots=True)
class Sum(Field):
    """The sum of numbers of one reply: the input power of two PV trackers as one PV power."""

    indices: tuple[int, ...]
    decimal: bool

    def read(self, fields: Fields, scale: float) -> int | None:
        found = [_number(fields, index, scale, self.decimal) for index in self.indices]
        return None if None in found else sum(cast("list[int]", found))

    def __str__(self) -> str:
        return f"{self.command} fields {' + '.join(map(str, self.indices))}"


@dataclass(frozen=True, slots=True)
class Count(Field):
    """How many fields the reply has: the layout of the firmware that sent it."""

    def read(self, fields: Fields, scale: float) -> int:
        return len(fields)

    def __str__(self) -> str:
        return f"the number of {self.command} fields"


@dataclass(frozen=True, slots=True)
class Text(Field):
    """A field as text."""

    index: int

    @property
    def text(self) -> bool:
        return True

    def read(self, fields: Fields, scale: float) -> str | None:
        return _at(fields, self.index)

    def __str__(self) -> str:
        return f"{self.command} field {self.index} (text)"


@dataclass(frozen=True, slots=True)
class Sized(Field):
    """A text after its own length: two digits LL, then the text in the first LL characters (padding follows)."""

    index: int

    @property
    def text(self) -> bool:
        return True

    def read(self, fields: Fields, scale: float) -> str | None:
        found = _at(fields, self.index) or ""
        size = int(found[:2]) if _LENGTH.match(found) else -1
        return found[2:2 + size] if 0 <= size <= len(found) - 2 else None

    def __str__(self) -> str:
        return f"{self.command} field {self.index} (text after its length)"


@dataclass(frozen=True, slots=True)
class Digits(Field):
    """The digits of a field as a number: «PI30» is 30."""

    index: int

    def read(self, fields: Fields, scale: float) -> int | None:
        digits = "".join(_DIGIT.findall(_at(fields, self.index) or ""))
        return int(digits) if digits else None

    def __str__(self) -> str:
        return f"{self.command} field {self.index} (its digits)"


@dataclass(frozen=True, slots=True)
class Char(Field):
    """The code of a field's first character («L» is 76), so the enum alone names the letters."""

    index: int

    def read(self, fields: Fields, scale: float) -> int | None:
        found = _at(fields, self.index)
        return ord(found[0]) if found else None

    def __str__(self) -> str:
        return f"{self.command} field {self.index} (its first character)"


@dataclass(frozen=True, slots=True)
class Bits(Field):
    """A string of «0» and «1» as a word of the listed positions: bit p is character p. A position left out never
    shows, and one beyond the string reads 0."""

    index: int
    positions: tuple[int, ...]

    @property
    def width(self) -> int:
        return max(self.positions) + 1

    def read(self, fields: Fields, scale: float) -> int | None:
        found = _at(fields, self.index) or ""
        if not _BITS.fullmatch(found):
            return None
        return sum(1 << position for position in self.positions if found[position:position + 1] == "1")

    def __str__(self) -> str:
        return f"{self.command} field {self.index}, characters {', '.join(map(str, self.positions))}"


@dataclass(frozen=True, slots=True)
class Flag(Field):
    """A letter of field 0 read as «E<on>D<off>», the markers in upper case and the letters in either: 1 after the E,
    0 after the D, None when the letter is absent."""

    letter: str

    def read(self, fields: Fields, scale: float) -> int | None:
        state: int | None = None
        found: int | None = None
        for char in _at(fields, 0) or "":
            if char in "ED":
                state = int(char == "E")
            elif char.lower() == self.letter.lower() and state is not None:
                found = state
        return found

    def __str__(self) -> str:
        return f"{self.command} flag {self.letter}"


@dataclass(frozen=True, slots=True)
class Code(Field):
    """A fault code as one bit of a word: 0 for «00», else 1 << code, so a status word names each code."""

    index: int

    @property
    def width(self) -> int:
        return 100                                      # a code has two digits

    def read(self, fields: Fields, scale: float) -> int | None:
        found = _at(fields, self.index) or ""
        if not _CODE.fullmatch(found) or int(found) >= self.width:
            return None
        return 1 << int(found) if int(found) else 0

    def __str__(self) -> str:
        return f"{self.command} field {self.index} (a fault code)"


@dataclass(frozen=True, slots=True)
class Flags(Field):
    """Fields of «0» or «1» as a word: bit i is field i."""

    indices: tuple[int, ...]

    @property
    def width(self) -> int:
        return max(self.indices) + 1

    def read(self, fields: Fields, scale: float) -> int | None:
        found = [_at(fields, index) for index in self.indices]
        if not all(item in ("0", "1") for item in found):
            return None
        return sum(1 << index for index, item in zip(self.indices, found) if item == "1")

    def __str__(self) -> str:
        return f"{self.command} fields {', '.join(map(str, self.indices))}"


@dataclass(frozen=True, slots=True)
class QueryBlock(Block[Field]):
    """A block read by one query, `command`, whose reply has at least `min_fields` fields (more are kept: firmware
    adds fields at the end). No refusal says that the device lacks the block (`absent` stays empty): the NAK also
    answers a request the line garbled, so an optional block that draws one backs off and is read again."""

    command: str = field(kw_only=True)
    min_fields: int = field(default=1, kw_only=True)

    def request(self) -> Query:
        return Query(self.command)

    def fits(self, reply: Response) -> bool:
        return (isinstance(reply, tuple) and len(reply) >= self.min_fields
                and all(isinstance(item, str) for item in reply))

    def holds(self, at: Field) -> bool:
        return at.command == self.command

    def raw(self, reply: Response, at: Field, scale: float) -> int | str | None:
        return at.read(cast("Fields", reply), scale)


# ---------------------------------------------------------------- the grammar of a location's document form

def _index(value: Any) -> int | None:
    return value if is_int(value) and value >= 0 else None


def _indices(value: Any) -> tuple[int, ...] | None:
    """A non-empty list of distinct indices, as a tuple."""
    found = tuple(value) if isinstance(value, list) else ()
    distinct = all(_index(item) is not None for item in found) and len(set(found)) == len(found)
    return found if found and distinct else None


def _letter(value: Any) -> str | None:
    return value if isinstance(value, str) and len(value) == 1 and value.isascii() and value.isalpha() else None


# what a document form lists after the command, by the name a kind gives each slot
_SLOTS: Mapping[str, Callable[[Any], Any]] = MappingProxyType(
    {"index": _index, "[indices]": _indices, "[positions]": _indices, "letter": _letter})


@dataclass(frozen=True, slots=True)
class Kind:
    """A location kind of a dialect's grammar: how it makes its location from the command and its slots, and the slots
    its document form lists after the command (none: the command alone, as in {"count": "QPIRI"})."""

    make: Callable[..., Field]
    slots: tuple[str, ...] = ()

    @property
    def form(self) -> str:
        """Its document form, as the V1 text shows it."""
        return f"[command, {', '.join(self.slots)}]" if self.slots else "command"


def _setter(value: Any) -> Setters | None:
    """A document's `set`: a non-empty text, or a non-empty list of non-empty texts (kept as a tuple); else None."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, list) and value and all(isinstance(item, str) and item for item in value):
        return tuple(value)
    return None


def parse(value: Any, kinds: Mapping[str, Kind]) -> Field | None:
    """A location from its document form: exactly one kind of `kinds`, a command of A-Z and 0-9, its slots, and
    optionally `set` (a null one is absent, as every null field of a document); None when it is malformed (V1)."""
    if not isinstance(value, dict):
        return None
    named = [name for name in value if name != "set"]
    kind = kinds.get(named[0]) if len(named) == 1 else None
    setter = _setter(value.get("set"))
    if kind is None or value.get("set") is not None and setter is None:
        return None
    parts = value[named[0]] if kind.slots else [value[named[0]]]
    if not isinstance(parts, list) or len(parts) != 1 + len(kind.slots) \
            or not isinstance(parts[0], str) or not COMMAND.fullmatch(parts[0]):
        return None
    slots = [_SLOTS[slot](item) for slot, item in zip(kind.slots, parts[1:])]
    return None if None in slots else kind.make(parts[0], *slots, setter=setter)


def grammar(kinds: Mapping[str, Kind]) -> str:
    """The V1 text of a location that does not parse (`Schema.location`): the kinds, grouped by their document form."""
    forms: dict[str, list[str]] = {}
    for name, kind in kinds.items():
        forms.setdefault(kind.form, []).append(name)
    shown = [f"{{{'|'.join(names)}: {form}}}" for form, names in forms.items()]
    return (f"must be {', '.join(shown[:-1])} or {shown[-1]}, a command of A-Z and 0-9, with an optional set (a format "
            "or a list of texts)")
