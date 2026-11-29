"""The transport contract (DEVELOPING §2.4): what the framework asks of a way to reach an inverter.

A transport is a stateless class whose methods are pure functions: it reads and writes its link in the entry data
and in its form, keys the link's endpoint, says which engines it carries, and names the flow error that explains a
failure. How it opens a port is its other side, `shell.connect.Connector`, which the same class implements. A new
transport is a new class under `transports/`, registered by the composition root: nothing in the core changes.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal

if TYPE_CHECKING:
    from .engine import Engine
    from .profile import LinkDefaults, Profile
    from .types import LinkError

type FieldKind = Literal["serial_port", "host", "number", "choice"]
SECTION = "link"                                      # the collapsed «Link settings» section of every form


class Link(ABC):
    """A configured connection: a transport's own frozen dataclass subclasses it."""

    __slots__ = ()
    transport: ClassVar[str]                          # the kind of the transport the link belongs to

    @property
    @abstractmethod
    def endpoint(self) -> str:
        """The key of its endpoint: the links that share one share its connection (DEVELOPING §7.6); ValueError
        when the link names none."""


@dataclass(frozen=True, slots=True)
class Field:
    """One field of a transport's form: the glue renders it, the transport reads the values back (`from_form`)."""

    key: str
    kind: FieldKind
    section: bool = False                             # inside the collapsed «Link settings» section
    optional: bool = False                            # may be left empty
    low: int = 0                                      # a number's range
    high: int = 0
    options: tuple[str, ...] = ()                     # a choice's options (labelled by selector.<key>.options)


class Transport(ABC):
    """A way to reach an inverter (DEVELOPING §2.4): a subclass sets the class attributes and implements the
    methods; one instance serves every entry of its kind."""

    kind: ClassVar[str]                               # the `transport` of the entry data and of a family's list
    fields: ClassVar[tuple[Field, ...]]               # its form, in order
    address_field: ClassVar[str]                      # the field an unusable address shows its error on
    errors: ClassVar[frozenset[str]]                  # its own flow error keys (config.error.<key>)
    defaults_fields: ClassVar[Mapping[str, str]] = {}    # the family `link` fields it reads, by field-reference kind
    takes_port: ClassVar[bool] = False                   # a family's `link.tcp_ports` may give its default port
    opening_s: ClassVar[float] = 0.0                     # what opening its link may add to a first request (§7.3)
    example: ClassVar[str] = ""                          # the `{example_url}` of `invalid_address` on its form

    @abstractmethod
    def carries(self, engine: Engine) -> bool:
        """Whether its ports carry this engine's requests."""

    @abstractmethod
    def parse(self, data: Mapping[str, Any]) -> Link:
        """The link in an entry's data; `core.entry.EntryError` for a missing key or a bad value."""

    @abstractmethod
    def data(self, link: Link) -> dict[str, Any]:
        """The entry data of a link, flat, the transport's kind included."""

    @abstractmethod
    def from_form(self, values: Mapping[str, Any]) -> Link:
        """The link the form's values give (it may belong to another transport: a socket URL typed into a serial
        port is RTU over TCP); ValueError for an unusable address."""

    @abstractmethod
    def form_values(self, link: Link) -> dict[str, Any]:
        """A link as its form shows it (the `link` section nested)."""

    @abstractmethod
    def diagnose(self, error: LinkError, *, frame_seen: bool) -> str:
        """The flow error that explains a failed probe on this transport: total over every error and `frame_seen`
        (whether any reply came back at all)."""

    def defaults(self, families: Iterable[Profile]) -> dict[str, Any]:
        """The form's defaults: each field its families agree on (a field they differ on has none)."""
        links = [family.link for family in families if self.kind in family.transports]
        found: dict[str, set[Any]] = {name: {link.values[name] for link in links if name in link.values}
                                      for name in self.defaults_fields}
        if self.takes_port:
            found["tcp_port"] = {link.ports[self.kind] for link in links if self.kind in link.ports}
        return {name: values.pop() for name, values in found.items() if len(values) == 1}

    def accepts(self, defaults: LinkDefaults) -> bool:
        """Whether a family's link defaults suit this transport (V1); every field it reads is present."""
        return all(name in defaults.values for name in self.defaults_fields)

    def placeholders(self, link: Link | None) -> dict[str, str]:
        """The values the flow error texts name: the link's fields as text, empty while no address parsed."""
        values = self.data(link) if link is not None else {}
        return {field.key: "" if values.get(field.key) is None else str(values[field.key]) for field in self.fields}

    def prefill(self, link: Link, others: Iterable[Link]) -> Link | None:
        """The link with what another entry on its endpoint fixes for it (a shared bus's line settings), or None."""
        return None

    def texts(self) -> frozenset[str]:
        """The translation paths it needs: its step and menu entries, its errors and its choices' options."""
        options = (f"selector.{field.key}.options.{option}" for field in self.fields for option in field.options)
        return frozenset({f"config.step.{self.kind}", f"config.step.user.menu_options.{self.kind}",
                          f"config.step.reconfigure.menu_options.{self.kind}",
                          *(f"config.error.{error}" for error in self.errors), *options})
