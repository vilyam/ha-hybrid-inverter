"""The transport contract (DEVELOPING §2.4): what the framework asks of a way to reach an inverter, and the readers
of the entry data.

A link is a transport's own frozen dataclass whose fields carry their `Field` facts. From them alone it reads and
writes itself in the entry data (`parse`, `data`: its attribute names are the stored keys, so they never change) and
in its form (`from_form`, `form_values`). A transport is a stateless class, one instance per kind: it says which
engines its ports carry, how its families' link defaults fill and suit its form, and which flow error explains a
failure. How it opens a port is its other side, `shell.connect.Connector`. A new transport is a new link and a new
class under `transports/`, registered by the composition root: nothing in the core changes. A field kind beyond the
four of `FieldKind` is a change of this contract.
"""
from __future__ import annotations

import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType, NoneType
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

from .keys import DATA_TRANSPORT
from .types import SILENT, FlowError, LinkError, is_int

if TYPE_CHECKING:
    from .engine import Engine
    from .profile import LinkDefaults, Profile

type FieldKind = Literal["serial_port", "host", "number", "choice"]
SECTION = "link"                                      # the collapsed «Link settings» section of every form
_FACTS = "facts"                                      # a link field's metadata key of its Field
_NO_OPTIONS: Mapping[str, str] = MappingProxyType({})
_SHARED: Mapping[LinkError, FlowError] = MappingProxyType({   # the flow errors every transport shares
    LinkError.CONFLICT: FlowError.LINK_SETTINGS_CONFLICT, LinkError.REJECTED: FlowError.DEVICE_EXCEPTION,
    LinkError.UNKNOWN: FlowError.UNKNOWN})


# ---------------------------------------------------------------- the readers of the entry data

class EntryError(ValueError):
    """The entry data cannot be used: a key is missing or a value has the wrong type or range."""


def get(data: Mapping[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    """`data[key]` when it has the type `kind` (a bool is no int); EntryError otherwise."""
    if key not in data:
        raise EntryError(f"{key} is missing")
    found = data[key]
    if isinstance(found, bool) and kind is not bool or not isinstance(found, kind):
        raise EntryError(f"{key} has the wrong type: {found!r}")
    return found


def text(data: Mapping[str, Any], key: str) -> str:
    """`data[key]`, a text that is not empty; EntryError otherwise."""
    found = get(data, key, str)
    if not found:
        raise EntryError(f"{key} is empty")
    return found


def number(data: Mapping[str, Any], key: str, low: int, high: int) -> int:
    """`data[key]`, an int from `low` to `high`; EntryError otherwise."""
    found = get(data, key, int)
    if not low <= found <= high:
        raise EntryError(f"{key} is outside {low}-{high}: {found}")
    return found


def host(typed: str) -> str:
    """A typed host name or address; ValueError for none, a space, a URL or path, or a `host:port` in one field."""
    found = typed.strip()
    if not found or any(char.isspace() for char in found) or "/" in found or found.count(":") == 1:
        raise ValueError(f"not a host name or address: {typed!r}")   # two colons or more: an IPv6 literal
    return found


# ---------------------------------------------------------------- links

@dataclass(frozen=True, slots=True)
class Field:
    """The facts of one link field: how its form shows it, and what its families' link defaults give it."""

    kind: FieldKind
    section: bool = False                             # inside the collapsed «Link settings» section
    optional: bool = False                            # may be left empty: None
    low: int = 0                                      # a number's range
    high: int = 0
    options: Mapping[str, str] = _NO_OPTIONS          # a choice: stored value -> form option (selector.<name>.options)
    family: Literal["value", "port"] | None = None    # its default: the families' link.values[name] or link.ports[kind]

    def fits(self, value: Any) -> bool:
        """Whether a stored value suits it: a number within its range, one of its choice's values, a text."""
        if self.kind == "number":
            return is_int(value) and self.low <= value <= self.high
        if self.kind == "choice":
            return value in self.options
        return isinstance(value, str) and bool(value)


def facts(kind: FieldKind, **given: Any) -> Mapping[str, Field]:
    """A link field's metadata: `port: str = dataclasses.field(metadata=facts("serial_port"))`."""
    return MappingProxyType({_FACTS: Field(kind, **given)})


def _stored(data: Mapping[str, Any], name: str, field: Field) -> Any:
    """A field's value in the entry data: a number within its range, a choice's value, a text; an optional field's
    key must be there, its empty text is None."""
    if field.kind == "number":
        return number(data, name, field.low, field.high)
    if field.optional:
        return get(data, name, (str, NoneType)) or None
    found = text(data, name)
    if field.kind == "choice" and found not in field.options:
        raise EntryError(f"{name} is none of {tuple(field.options)}: {found!r}")
    return found


def _typed(field: Field, value: Any) -> Any:
    """A field's value as its form gives it: a choice's option as its value, a number as it is, a text stripped (a
    host checked, an optional one empty as None)."""
    if field.kind == "choice":
        return {option: stored for stored, option in field.options.items()}[value]
    if field.kind == "number":
        return value
    typed = (value or "").strip()
    if field.optional and not typed:
        return None
    return host(typed) if field.kind == "host" else typed


@dataclass(frozen=True, slots=True)
class Link(ABC):
    """A configured connection: a transport's own frozen, keyword-only dataclass subclasses it, each field with its
    `facts`, in the order its form shows them."""

    transport: ClassVar[str]                          # the kind of the transport the link belongs to

    @property
    @abstractmethod
    def endpoint(self) -> str:
        """The key of its endpoint: the links that share one share its connection (DEVELOPING §7.6)."""

    @classmethod
    def fields(cls) -> tuple[tuple[str, Field], ...]:
        """Its fields with their facts, in form order."""
        return tuple((item.name, item.metadata[_FACTS]) for item in dataclasses.fields(cls))

    @classmethod
    def parse(cls, data: Mapping[str, Any]) -> Self:
        """The link in an entry's data; EntryError for a missing key or a bad value."""
        return cls(**{name: _stored(data, name, field) for name, field in cls.fields()})

    @classmethod
    def from_form(cls, values: Mapping[str, Any]) -> Self:
        """The link its form's values give, the section's fields from the section; ValueError for an unusable
        host."""
        inside = values.get(SECTION) or {}
        return cls(**{name: _typed(field, (inside if field.section else values).get(name))
                      for name, field in cls.fields()})

    def data(self) -> dict[str, Any]:
        """Its entry data, flat, its transport's kind included."""
        return {DATA_TRANSPORT: self.transport, **{name: getattr(self, name) for name, _ in self.fields()}}

    def form_values(self) -> dict[str, Any]:
        """How its form shows it: the section's fields nested, a choice as its option."""
        shown: dict[str, Any] = {}
        inside: dict[str, Any] = {}
        for name, field in self.fields():
            value = getattr(self, name)
            (inside if field.section else shown)[name] = field.options[value] if field.kind == "choice" else value
        return {**shown, SECTION: inside} if inside else shown

    def placeholders(self) -> dict[str, str]:
        """Its fields as the flow error texts name them."""
        return {name: "" if (value := getattr(self, name)) is None else str(value) for name, _ in self.fields()}


# ---------------------------------------------------------------- transports

class Transport[L: Link](ABC):
    """A way to reach an inverter, its pure side (DEVELOPING §2.4): a subclass names its link and its flow errors and
    says which engines it carries; one instance serves every entry of its kind."""

    link: type[L]                                     # its link: its fields, in form order
    diagnoses: ClassVar[Mapping[LinkError, str]]      # its own flow error keys by failure (config.error.<key>)
    silent: ClassVar[str]                             # its flow error when nothing framed came back
    opening_s: ClassVar[float] = 0.0                  # what opening its link may add to a first request (§7.3)
    example: ClassVar[str] = ""                       # the `{example_url}` of `invalid_address` on its form

    @property
    def kind(self) -> str:
        """The `transport` of the entry data and of a family's list: its link's."""
        return self.link.transport

    @property
    def takes_port(self) -> bool:
        """Whether a family's `link.tcp_ports` gives one of its fields a default."""
        return any(field.family == "port" for _, field in self.link.fields())

    @property
    def address_field(self) -> str:
        """The field an unusable address shows its error on: its host or its serial port."""
        return next(name for name, field in self.link.fields() if field.kind in ("host", "serial_port"))

    @property
    def errors(self) -> frozenset[str]:
        """Its own flow error keys; a key its connector's `prepare` raises is one of them."""
        return frozenset({*self.diagnoses.values(), self.silent})

    @abstractmethod
    def carries(self, engine: Engine) -> bool:
        """Whether its ports carry this engine's requests."""

    def from_form(self, values: Mapping[str, Any]) -> Link:
        """The link its form's values give: its own, or another transport's (a socket URL typed into a serial port
        is RTU over TCP); ValueError for an unusable address."""
        return self.link.from_form(values)

    def defaults(self, families: Iterable[Profile]) -> dict[str, Any]:
        """The form's defaults: each field its families agree on (a field they differ on has none), a choice as its
        option."""
        links = [family.link for family in families if self.kind in family.transports]
        found: dict[str, Any] = {}
        for name, field in self.link.fields():
            if field.family is None:
                continue
            seen = ({link.values[name] for link in links if name in link.values} if field.family == "value"
                    else {link.ports[self.kind] for link in links if self.kind in link.ports})
            if len(seen) == 1:
                value = seen.pop()
                found[name] = field.options.get(str(value), value) if field.kind == "choice" else value
        return found

    def accepts(self, defaults: LinkDefaults) -> bool:
        """Whether a family's link defaults suit it (V1): each value field there and fitting, a port within its
        field's range when the family gives one."""
        port = defaults.ports.get(self.kind)

        def suits(name: str, field: Field) -> bool:
            if field.family == "value":
                return name in defaults.values and field.fits(defaults.values[name])
            return port is None or field.fits(port)

        return all(suits(name, field) for name, field in self.link.fields() if field.family is not None)

    def diagnose(self, error: LinkError, *, frame_seen: bool) -> str:
        """The flow error that explains a failed probe, total over every error and `frame_seen` (whether any reply
        came back at all): its silent one when no frame did and the error says nothing more, its own for an error of
        its own, else the one every transport shares."""
        if not frame_seen and error in SILENT:
            return self.silent
        return self.diagnoses.get(error) or str(_SHARED[error])

    def prefill(self, link: L, others: Iterable[Link]) -> L | None:
        """The link with what another entry on its endpoint fixes for it (a shared bus's line settings), or None."""
        return None

    def texts(self) -> frozenset[str]:
        """The translation paths it needs: its step and menu entries, its errors and its choices' options."""
        options = (f"selector.{name}.options.{option}" for name, field in self.link.fields()
                   for option in field.options.values())
        return frozenset({f"config.step.{self.kind}", f"config.step.user.menu_options.{self.kind}",
                          f"config.step.reconfigure.menu_options.{self.kind}",
                          *(f"config.error.{error}" for error in self.errors), *options})
