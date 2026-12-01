"""What the two Voltronic engines share (DEVELOPING §2.4): the query block, the requests, a location of the dialect's
grammar, and the engines' own rules (DEVELOPING §4.5) on a built profile; pure.

V1: every block sends a command of A-Z and 0-9 and needs at least one field, and a channel or a setting reads a
number at a scale above 0. V4: a status word lies at a bits, code or flags location. V6: a written setting's range
runs from its min up to its max on a step of 1 or more, and its setter gives a text for every raw its policy admits
(a format's texts all of one length) in printable ASCII without "(", "^", CR or LF. V7: no such text starts with a
command the dialect never sends; the engine's `unwritable` names the same settings, the second line of defence of
DEVELOPING §8.2. Every admitted raw is judged, not only a range's ends, so a list or a format cannot hide a command
between them.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any, ClassVar, cast

from ...core.engine import Engine, Problem, Schema
from ...core.profile import EnumMap, Profile, SettingSpec
from .locations import COMMAND, Bits, Code, Field, Flags, Kind, Query, QueryBlock, Setter, grammar, parse

_SENT = re.compile(r"[\x20-\x27\x29-\x5d\x5f-\x7e]+")     # printable ASCII but "(" and "^", which start a reply


def dialect_schema(kinds: Mapping[str, Kind]) -> Schema:
    """A dialect's part of the profile documents: the query block's own fields and its location grammar; no top-level
    field of its own, since the commands it never sends are code."""
    return Schema(block="command:str min_fields:int?", location=grammar(kinds))


def _admitted(spec: SettingSpec, enums: Mapping[str, EnumMap]) -> tuple[int, ...]:
    """Every raw a write policy admits: each raw of its range on its step (none on a step below 1, which V6
    reports), or the raw of each of its values."""
    w, table = spec.write, enums.get(spec.enum or "")
    if w is None:
        return ()
    if w.range is not None:
        return tuple(range(w.range.min, w.range.max + 1, w.range.step)) if w.range.step >= 1 else ()
    return tuple(raw for slug in w.values or () if table is not None and (raw := table.raw(slug)) is not None)


def _text(at: Field, raw: int) -> str | None:
    """The setter text of a raw; None when the location gives none."""
    try:
        return at.write(raw, 1.0, None).text
    except (ValueError, LookupError, TypeError, AttributeError):    # also what str.format raises for a bad format
        return None


def _written(p: Profile) -> Iterator[tuple[str, Field, tuple[str | None, ...]]]:
    """Each written setting, its location and the setter texts of every raw its policy admits."""
    for key, spec in p.settings.items():
        if spec.write is not None:
            at = cast(Field, spec.at)
            yield key, at, tuple(_text(at, raw) for raw in _admitted(spec, p.enums))


def _blocks(p: Profile) -> Iterator[Problem]:
    """V1: every block sends a command of A-Z and 0-9 and needs at least one field."""
    for block in p.every_block:
        query = cast(QueryBlock, block)
        if not COMMAND.fullmatch(query.command) or query.min_fields < 1:
            yield "V1", f"blocks.{block.key}", "needs a command of A-Z and 0-9 and min_fields of 1 or more"


def _kinds(p: Profile) -> Iterator[Problem]:
    """V1: a channel or a setting reads a number, at a scale above 0 (a PI30 decimal is divided by it); V4: a status
    word lies at a bits, code or flags location."""
    numbers = [*((f"channels.{key}", c.at, c.scale) for key, c in p.channels.items()),
               *((f"settings.{key}", s.at, s.scale) for key, s in p.settings.items())]
    yield from (("V1", path, "must be a kind that reads a number") for path, at, _ in numbers if at.text)
    yield from (("V1", path, "needs a scale above 0") for path, _, scale in numbers if not scale > 0)
    yield from (("V4", f"status_words.{word.key}", "must be a bits, code or flags location") for word in p.status
                if not isinstance(word.at, Bits | Code | Flags))


def _setters(p: Profile) -> Iterator[Problem]:
    """V6: a written setting's range runs from its min up to its max on a step of 1 or more, and its setter gives a
    text for every raw its policy admits, a format's texts of one length, each printable ASCII without "(", "^", CR or
    LF."""
    for key, spec in p.settings.items():
        span = spec.write.range if spec.write is not None else None
        if span is not None and not (span.min <= span.max and span.step >= 1):
            yield "V6", f"settings.{key}.write.range", "needs min <= max and a step of 1 or more"
    for key, at, texts in _written(p):
        sent, path = [text for text in texts if text is not None], f"settings.{key}.at"
        if at.setter is None:
            yield "V6", path, "a written setting needs a set"
        elif len(sent) < len(texts):
            yield "V6", path, "the set gives no text for a value the write admits"
        elif isinstance(at.setter, str) and len({len(text) for text in sent}) > 1:
            yield "V6", path, "the set's format gives texts of different lengths over the range"
        elif not all(_SENT.fullmatch(text) for text in sent):
            yield "V6", path, "a setter text is printable ASCII without (, ^, CR or LF"


class Voltronic(Engine):
    """A Voltronic text dialect: a query per block, the locations of its grammar (`kinds`), the setters its documents
    give, and the setter commands it never sends, whatever a document says (`never`)."""

    block_type = QueryBlock
    requests = frozenset({Query, Setter})
    kinds: ClassVar[Mapping[str, Kind]]                 # the dialect's location grammar
    never: ClassVar[tuple[str, ...]]                    # setter commands never sent

    def location(self, value: Any) -> Field | None:
        return parse(value, self.kinds)

    def unwritable(self, profile: Profile, document: Mapping[str, Any]) -> frozenset[str]:
        """The written settings with a setter text that starts with a command of `never` (V7)."""
        return frozenset(key for key, _, texts in _written(profile)
                         if any(text is not None and text.startswith(self.never) for text in texts))

    def problems(self, profile: Profile, document: Mapping[str, Any]) -> Iterator[Problem]:
        yield from _blocks(profile)
        yield from _kinds(profile)
        yield from _setters(profile)
        yield from (("V7", f"settings.{key}", "its setter starts with a command that is never sent")
                    for key in sorted(self.unwritable(profile, document)))
