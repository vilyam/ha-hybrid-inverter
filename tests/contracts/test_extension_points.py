"""The extension points hold (DEVELOPING §2.4): a protocol and a transport the core has never seen plug in through
`Extensions` alone.

`ToyText` is a text protocol of the PI30 kind (a query per block, a reply of space-separated fields ending in CR,
ACK and NAK for a write), with locations, blocks and requests of its own; `ToyLoop` is a transport with a link and a
form of its own that carries any engine with frames. Both are defined here and registered only here. The catalogue
reads their documents (the mini fixture's, rewritten into the protocol's terms), and the core plans, sends, decodes,
records, refuses, identifies and diagnoses through them: no module of the core or the shell names either.
"""
from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import timezone
from functools import partial
from types import MappingProxyType
from typing import Any, ClassVar

import pytest

from custom_components.hybrid_inverter.core.catalogue import build_catalogue, problems
from custom_components.hybrid_inverter.core.cycle import reduce_cycle
from custom_components.hybrid_inverter.core.effects import Decoded, PlannedRequest, Port, PortError, TxOk
from custom_components.hybrid_inverter.core.engine import (Engine, Frames, Garbled, Location, Refused, Schema,
                                                           channel_value)
from custom_components.hybrid_inverter.core.entry import EntryError, make_ctx
from custom_components.hybrid_inverter.core.expr import Pred, evaluate
from custom_components.hybrid_inverter.core.extensions import Extensions
from custom_components.hybrid_inverter.core.flow import probe_outcome
from custom_components.hybrid_inverter.core.identity import classify
from custom_components.hybrid_inverter.core.options import defaults, effective
from custom_components.hybrid_inverter.core.profile import Block, Profile
from custom_components.hybrid_inverter.core.state import (EndpointView, EntryView, Identity, IdentityKind,
                                                          IdentityState, InstallFacts, LinkKind, LinkState, ReadingKind)
from custom_components.hybrid_inverter.core.transport import Field, Link, Transport
from custom_components.hybrid_inverter.core.types import Cadence, FlowError, LinkError, LocalDay, SupportLevel
from custom_components.hybrid_inverter.shell.carrier import Carrier, CodecPort
from custom_components.hybrid_inverter.shell.connect import Connector, Host
from custom_components.hybrid_inverter.shell.port import EndpointRecord, run_sequence
from tests.support.builders import START, make_state
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_DOCUMENTS, MINI_REGISTERS, MINI_SERIAL

DAY = LocalDay("2026-11-29")


# ---------------------------------------------------------------- a text protocol of the PI30 kind

@dataclass(frozen=True, slots=True)
class ToyField(Location):
    """The `index`-th field of the reply to `command`: a number, a text, or a string of bits (bit n is char n)."""

    command: str
    index: int
    kind: str = "field"


@dataclass(frozen=True, slots=True)
class ToyBlock(Block):
    """A block read by one query."""

    command: str = field(kw_only=True)


@dataclass(frozen=True, slots=True)
class ToyQuery:
    command: str


@dataclass(frozen=True, slots=True)
class ToySet:
    text: str


class ToyFrames(Frames):
    """`command\\r` out; `(f0 f1 …\\r`, `(ACK\\r` or `(NAK\\r` back."""

    def encode(self, request: Any, unit: int) -> bytes:
        return (request.command if isinstance(request, ToyQuery) else request.text).encode("ascii") + b"\r"

    def size(self, request: Any, received: bytes) -> int | None:
        return received.index(b"\r") + 1 if b"\r" in received else None

    def decode(self, request: Any, unit: int, reply: bytes) -> Any:
        text = reply.rstrip(b"\r").decode("ascii")
        if text == "(NAK":
            raise Refused(None)
        if not text.startswith("("):
            raise Garbled(text)
        if isinstance(request, ToySet):
            if text != "(ACK":
                raise Garbled(text)
            return None
        return tuple(text[1:].split(" "))


class ToyText(Engine):
    kind = "toy_text"
    speaks = "toy"
    schema = Schema(block="command:str", location="must be {field|text|bits: [command, index]}")
    absent = frozenset({None})                  # a NAK to an optional query: the device has no such block
    frames = ToyFrames()

    def location(self, value: Any) -> ToyField | None:
        if not isinstance(value, dict) or len(value) != 1:
            return None
        (kind, spec), = value.items()
        ok = kind in ("field", "text", "bits") and isinstance(spec, list) and len(spec) == 2 and \
            isinstance(spec[0], str) and isinstance(spec[1], int) and spec[1] >= 0
        return ToyField(spec[0], spec[1], kind) if ok else None

    def block(self, item: Mapping[str, Any], cadence: Cadence, canary: Pred | None) -> ToyBlock:
        return ToyBlock(item["key"], cadence, item.get("optional", False), canary, command=item["command"])

    def holders(self, at: Location, blocks: Iterable[Block]) -> list[str]:
        return [b.key for b in blocks if isinstance(b, ToyBlock) and isinstance(at, ToyField)
                and b.command == at.command]

    def is_text(self, at: Location) -> bool:
        return isinstance(at, ToyField) and at.kind == "text"

    def bits(self, at: Location) -> int:
        return 32

    def _commands(self, profile: Profile) -> dict[str, str]:
        return {b.key: b.command for b in profile.every_block if isinstance(b, ToyBlock)}

    def plan(self, profile: Profile, keys: tuple[str, ...]) -> tuple[PlannedRequest, ...]:
        commands = self._commands(profile)
        return tuple(PlannedRequest(key, ToyQuery(commands[key])) for key in keys)

    @staticmethod
    def _raw(at: Any, fields: Mapping[str, tuple[str, ...]]) -> int | str | None:
        found = fields.get(at.command)
        if found is None or at.index >= len(found):
            return None
        text = found[at.index]
        if at.kind == "text":
            return text
        if at.kind == "bits":
            return sum(1 << n for n, char in enumerate(text) if char == "1")
        return int(text)

    def _fields(self, profile: Profile, responses: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
        commands = self._commands(profile)
        return {commands[key]: reply for key, reply in responses.items() if key in commands and isinstance(reply, tuple)}

    def plausible(self, profile: Profile, planned: PlannedRequest, response: Any) -> bool:
        if not isinstance(planned.request, ToyQuery):
            return True
        block = next(b for b in profile.every_block if b.key == planned.key)
        if not isinstance(response, tuple) or block.canary is None:
            return isinstance(response, tuple)
        fields = {planned.request.command: response}
        raws = {spec.key: raw for spec in (*profile.channels.values(), *profile.settings.values())
                if spec.block == block.key and isinstance(raw := self._raw(spec.at, fields), int)}
        return evaluate(block.canary, raws) is True

    def decode(self, profile: Profile, responses: Mapping[str, Any]) -> Decoded:
        fields = self._fields(profile, responses)
        values = {key: channel_value(spec, raw, profile.enums) for key, spec in profile.channels.items()
                  if (raw := self._raw(spec.at, fields)) is not None}
        settings = {key: raw for key, spec in profile.settings.items() if isinstance(raw := self._raw(spec.at, fields), int)}
        status = {word.key: raw for word in profile.status if isinstance(raw := self._raw(word.at, fields), int)}
        identity = {name: raw for name, idf in profile.identity.fields.items()
                    if (raw := self._raw(idf.at, fields)) is not None}
        return Decoded(MappingProxyType(values), MappingProxyType(settings), MappingProxyType(status),
                       MappingProxyType(identity))

    def read_for(self, profile: Profile, key: str) -> PlannedRequest:
        return self.plan(profile, (profile.settings[key].block,))[0]

    def encode_write(self, profile: Profile, key: str, raw: int) -> ToySet:
        at = profile.settings[key].at
        assert isinstance(at, ToyField)
        return ToySet(f"SET {at.command} {at.index} {raw}")

    def describe(self, request: Any) -> Mapping[str, int | str]:
        return MappingProxyType({"command": request.command if isinstance(request, ToyQuery) else request.text})


# ---------------------------------------------------------------- a transport with a link and a form of its own

@dataclass(frozen=True, slots=True)
class ToyLink(Link):
    transport: ClassVar[str] = "toy_loop"
    name: str

    @property
    def endpoint(self) -> str:
        return f"toy://{self.name}"


class ToyInverter:
    """The device at the far end: fields per query, `SET command index value` writes, NAK for unknown queries."""

    def __init__(self, fields: dict[str, list[str]]) -> None:
        self.fields, self.sent = fields, []

    def answer(self, payload: bytes) -> bytes:
        text = payload.rstrip(b"\r").decode("ascii")
        self.sent.append(text)
        if text.startswith("SET "):
            _, command, index, value = text.split(" ")
            self.fields[command][int(index)] = value
            return b"(ACK\r"
        if text not in self.fields:
            return b"(NAK\r"
        return ("(" + " ".join(self.fields[text]) + "\r").encode("ascii")


class ToyCarrier(Carrier):
    def __init__(self, inverter: ToyInverter) -> None:
        self._inverter = inverter

    @property
    def connected(self) -> bool:
        return True

    async def exchange(self, payload: bytes, size: Callable[[bytes], int | None],
                       decode: Callable[[bytes], Any]) -> Any:
        reply = self._inverter.answer(payload)
        assert size(reply) == len(reply)
        try:
            return decode(reply)
        except Refused as err:
            raise PortError(LinkError.REJECTED, err.code) from err
        except Garbled as err:
            raise PortError(LinkError.PROTOCOL) from err

    async def recycle(self) -> None:
        pass


class ToyLoop(Transport, Connector):
    kind = "toy_loop"
    fields = (Field("name", "host"),)
    address_field = "name"
    errors = frozenset({"toy_silent", "toy_garbled", "toy_closed"})

    def __init__(self, inverter: ToyInverter | None = None) -> None:
        self.inverter = inverter

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None

    def parse(self, data: Mapping[str, Any]) -> ToyLink:
        if not isinstance(data.get("name"), str) or not data["name"]:
            raise EntryError("name is missing")
        return ToyLink(data["name"])

    def data(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, ToyLink)
        return {"transport": self.kind, "name": link.name}

    def from_form(self, values: Mapping[str, Any]) -> ToyLink:
        name = str(values.get("name") or "").strip()
        if not name:
            raise ValueError("no name")
        return ToyLink(name)

    def form_values(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, ToyLink)
        return {"name": link.name}

    def diagnose(self, error: LinkError, *, frame_seen: bool) -> str:
        if not frame_seen and error in (LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE):
            return "toy_silent"
        shared = {LinkError.CONFLICT: FlowError.LINK_SETTINGS_CONFLICT, LinkError.REJECTED: FlowError.DEVICE_EXCEPTION}
        return str(shared[error]) if error in shared else ("toy_garbled" if error == LinkError.PROTOCOL
                                                           else "toy_closed")

    def open(self, link: Link, engine: Engine, host: Host,
             timing: tuple[float, float]) -> AbstractAsyncContextManager[Port]:
        return self._open(engine)

    @asynccontextmanager
    async def _open(self, engine: Engine) -> AsyncIterator[Port]:
        assert self.inverter is not None and engine.frames is not None
        yield CodecPort(ToyCarrier(self.inverter), engine.frames, 1)


# ---------------------------------------------------------------- the mini documents in the protocol's terms

def _toy_documents() -> dict[str, dict[str, Any]]:
    """The mini family and model, every block a query and every register location a field of its reply."""
    docs = copy.deepcopy(MINI_DOCUMENTS)
    family = next(doc for doc in docs.values() if doc["kind"] == "family")
    where: dict[int, tuple[str, int]] = {}
    for item in (*family["identity"]["blocks"], *family["blocks"], *family.get("probe_blocks", ())):
        command, start, count = item["key"].upper(), item.pop("start"), item.pop("count")
        where.update({start + i: (command, i) for i in range(count)})
        item["command"] = command

    def field(at: dict[str, Any], kind: str = "field") -> dict[str, Any]:
        (codec, spec), = at.items()
        address = spec[0] if isinstance(spec, list) else spec
        return {"text" if codec == "ascii" else kind: list(where[address])}

    for spec in (*family["channels"], *family["settings"]):
        spec["at"] = field(spec["at"])
    for word in family.get("status_words", ()):
        word["at"] = field(word["at"], "bits")
    family["identity"]["fields"] = {name: field(at) for name, at in family["identity"]["fields"].items()}
    family.pop("never_write", None)
    family.update(engine="toy_text", transports=["toy_loop"], link={},
                  timing={**family["timing"], "transport_allowance_s": {"toy_loop": 0.5}})
    return docs


def _inverter() -> ToyInverter:
    """The mini device's registers as fields of the queries; the serial as the text of its identity field."""
    family = next(doc for doc in MINI_DOCUMENTS.values() if doc["kind"] == "family")
    fields: dict[str, list[str]] = {}
    for item in (*family["identity"]["blocks"], *family["blocks"], *family.get("probe_blocks", ())):
        fields[item["key"].upper()] = [str(MINI_REGISTERS.get(item["start"] + i, 0)) for i in range(item["count"])]
    fields["ID_SERIAL"][0] = MINI_SERIAL
    fields["STATUS"] = ["0", "0000100000000000"]       # the warning word (field 1): bit 4, overload
    del fields["PV"]                                   # the optional block this unit lacks: a NAK
    return ToyInverter(fields)


EXTENSIONS = Extensions.of(engines=(ToyText(),), transports=(ToyLoop(),))


@pytest.fixture(scope="module")
def catalogue() -> Any:
    return build_catalogue(_toy_documents(), EXTENSIONS)


# ---------------------------------------------------------------- the checks

def test_the_catalogue_reads_the_protocol_s_own_documents(catalogue: Any) -> None:
    model = catalogue.models["mini_3000"]
    assert model.engine == "toy_text" and model.transports == frozenset({"toy_loop"})
    assert all(isinstance(block, ToyBlock) for block in model.every_block)
    assert model.channels["grid_voltage"].at == ToyField("LIVE", 1) and model.channels["grid_voltage"].block == "live"
    assert model.settings["output_source_priority"].block == "config" and model.specifics is None


def test_the_catalogue_applies_the_protocol_s_rules_and_the_transport_s(catalogue: Any) -> None:
    docs = _toy_documents()
    family = next(doc for doc in docs.values() if doc["kind"] == "family")
    family["channels"][0]["at"] = {"register": 7}
    family["transports"] = ["toy_loop", "serial"]
    found = problems(docs, EXTENSIONS)
    assert any("V1 document.channels.mode.at: must be {field|text|bits: [command, index]}" in p for p in found)
    assert any("transport_kind" not in p and "'serial' is not one of toy_loop" in p for p in found)


async def test_the_probe_identifies_the_unit_through_the_new_engine_and_transport(catalogue: Any) -> None:
    family, transport = catalogue.families["mini_v1"], ToyLoop(_inverter())
    engine = EXTENSIONS.engines[family.engine]
    plan = engine.plan(family, tuple(block.key for block in family.identity.blocks))
    async with transport.open(ToyLink("bench"), engine, None, (1.0, 0.0)) as port:     # type: ignore[arg-type]
        results = await run_sequence(port, plan, FakeClock(), quiet_s=1.0, endpoint=EndpointRecord(),
                                     plausible=partial(engine.plausible, family))
    reading = classify({r.key: r.response for r in results if isinstance(r, TxOk)}, family, engine)
    assert reading is not None and reading.kind == ReadingKind.VALID and reading.identity.serial == MINI_SERIAL
    found = probe_outcome([(family.id, results, reading)], catalogue, transport, frozenset())
    assert (found.kind, found.resolution.profile_id) == ("ok", "mini_3000")


async def test_a_cycle_reads_records_and_decodes_through_the_new_engine(catalogue: Any) -> None:
    model, inverter = catalogue.models["mini_3000"], _inverter()
    transport, engine = ToyLoop(inverter), EXTENSIONS.engines["toy_text"]
    view = EntryView(MINI_SERIAL, ToyLink("bench"), "mini_v1", "mini_3000", _identity(model),
                     InstallFacts(has_pv=True))
    facts = InstallFacts(has_pv=True)
    ctx = make_ctx(model, engine, SupportLevel.FULL, view, effective(defaults(model, facts), model), (1.0, 0.0),
                   timezone.utc, transport)
    state = make_state(model, link=LinkState(LinkKind.UP, session=1),
                       identity=IdentityState(IdentityKind.CONFIRMED, view.identity, next_read_mono=START.mono + 3600))
    plan = engine.plan(model, tuple(block.key for block in model.blocks))
    async with transport.open(view.link, engine, None, (1.0, 0.0)) as port:          # type: ignore[arg-type]
        results = await run_sequence(port, plan, FakeClock(), quiet_s=1.0, endpoint=EndpointRecord(),
                                     plausible=partial(engine.plausible, model))
    snapshot, _ = reduce_cycle(state, results, START, DAY, ctx, EndpointView(0, START.mono))   # the same session
    assert snapshot.state.values["grid_voltage"] == pytest.approx(MINI_REGISTERS[101] * model.channels["grid_voltage"].scale)
    assert dict(snapshot.state.requests[0].request) == {"command": "LIVE"}
    assert snapshot.state.blocks["pv"].kind.value == "unsupported"         # its NAK: the engine's absent refusal
    assert snapshot.state.status["warning"] == 1 << 4


async def test_a_write_goes_out_in_the_protocol_s_terms(catalogue: Any) -> None:
    model, inverter = catalogue.models["mini_3000"], _inverter()
    engine, transport = EXTENSIONS.engines["toy_text"], ToyLoop(inverter)
    request = engine.encode_write(model, "output_source_priority", 2)
    async with transport.open(ToyLink("bench"), engine, None, (1.0, 0.0)) as port:     # type: ignore[arg-type]
        assert await port.transact(request) is None
        readback = await port.transact(engine.read_for(model, "output_source_priority").request)
    assert engine.decode(model, {"config": readback}).settings["output_source_priority"] == 2
    assert inverter.sent == ["SET CONFIG 1 2", "CONFIG"]


def test_the_transport_brings_its_form_texts_and_diagnoses() -> None:
    transport = ToyLoop()
    link = transport.from_form({"name": " bench "})
    assert transport.parse(transport.data(link)) == link and link.endpoint == "toy://bench"
    assert transport.texts() >= {"config.step.toy_loop", "config.step.user.menu_options.toy_loop",
                                 "config.error.toy_silent"}
    shared = {str(error) for error in FlowError}
    for error in LinkError:
        for seen in (False, True):
            assert transport.diagnose(error, frame_seen=seen) in transport.errors | shared
    with pytest.raises(EntryError):
        transport.parse({"transport": "toy_loop"})


def test_the_shipped_engine_is_unknown_to_the_new_registry() -> None:
    """The registry is the only place the engines meet: a Modbus family is no document of these extensions."""
    found = problems(MINI_DOCUMENTS, EXTENSIONS)
    assert any("V1 document.engine: names no engine" in p for p in found)


def _identity(model: Profile) -> Identity:
    """The identity of the model's own unit: the lowest match value of every match field."""
    return Identity(MINI_SERIAL, MappingProxyType({name: min(values) for name, values in model.match.items()}))
