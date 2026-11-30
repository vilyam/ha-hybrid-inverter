"""The extension points hold (DEVELOPING §2.4): a protocol and a transport the core has never seen plug in through
`Extensions` alone.

`ToyText` is a text protocol of the PI30 kind: a query per block, a reply of space-separated fields ending in CR,
numbers written in engineering units with their decimals ("230.1" at a 0.1 scale), a paired setter that sends its
partner's value with its own (PI18's MCHGV<bulk>,<float>), and one refusal, the NAK, that it names 1. `ToyLoop` is a
transport with a link of its own that carries any engine with frames. Both are defined and registered here only. The
catalogue reads their documents (the mini fixture's, rewritten into the protocol's terms); the core plans, sends,
decodes, records, refuses, identifies, writes and diagnoses through them, the shell runs them, and the support matrix
renders their family. No module of the core, the shell, the glue or the tools names either.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import importlib.util
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar, cast

import pytest

from custom_components.hybrid_inverter.core.blocks import plan, plausible, scaled
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, problems
from custom_components.hybrid_inverter.core.cycle import reduce_cycle
from custom_components.hybrid_inverter.core.effects import Port, Request, Response, TxOk
from custom_components.hybrid_inverter.core.engine import Block, Engine, Frames, Garbled, Location, Refused, Schema
from custom_components.hybrid_inverter.core.entry import make_ctx
from custom_components.hybrid_inverter.core.extensions import Extensions
from custom_components.hybrid_inverter.core.flow import probe_outcome
from custom_components.hybrid_inverter.core.identity import classify
from custom_components.hybrid_inverter.core.i18n import extension_keys
from custom_components.hybrid_inverter.core.keys import (DATA_FAMILY_ID, DATA_HAS_PV, DATA_IDENTITY, DATA_PROFILE_ID,
                                                         DATA_TRANSPORT, OPT_CHARGE_VOLTAGE_MAX_V, OPT_CONTROL_LEVEL)
from custom_components.hybrid_inverter.core.ops import CORE_OPS
from custom_components.hybrid_inverter.core.options import defaults, effective
from custom_components.hybrid_inverter.core.persist import bootstrap
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.state import (EndpointView, EntryView, Identity, IdentityKind,
                                                          IdentityState, InstallFacts, LinkKind, LinkState, LockKind,
                                                          ReadingKind, WriteRequest)
from custom_components.hybrid_inverter.core.transport import SECTION, EntryError, Link, facts
from custom_components.hybrid_inverter.core.types import (Actor, ControlLevel, FlowError, LinkError, LocalDay,
                                                          RejectMeaning, SupportLevel, Verdict)
from custom_components.hybrid_inverter.extensions import EXTENSIONS as SHIPPED
from custom_components.hybrid_inverter.shell.carrier import Carrier, CodecPort
from custom_components.hybrid_inverter.shell.connect import Connector, Host
from custom_components.hybrid_inverter.shell.device import DeviceShell
from custom_components.hybrid_inverter.shell.port import EndpointRecord, run_sequence
from custom_components.hybrid_inverter.transports.collector import Collector
from tests.integration.test_end_to_end import Sink, run
from tests.support.builders import START, make_state
from tests.support.fake_clock import FakeClock
from tests.support.fixtures import fixtures_of, responses, shipped_catalogue
from tests.support.mini_profile import MINI_DOCUMENTS, MINI_REGISTERS, MINI_SERIAL
from custom_components.hybrid_inverter.core.types import LinkTiming

ROOT = Path(__file__).resolve().parents[2]
DAY = LocalDay("2026-11-29")
NAK = 1                                          # the protocol's one refusal, by the number it gives it
TIMING = LinkTiming(1.0, 0.0)


# ---------------------------------------------------------------- a text protocol of the PI30 kind

@dataclass(frozen=True, slots=True)
class ToyQuery(Request):
    command: str


@dataclass(frozen=True, slots=True)
class ToySet(Request):
    text: str


@dataclass(frozen=True, slots=True)
class ToyField(Location):
    """The `index`-th field of the reply to `command`: a number in engineering units, a text, or a string of bits
    (bit n is char n); a number with a `partner` is set together with the partner field (PI18's pairs)."""

    command: str
    index: int
    kind: str = "number"
    partner: int | None = None

    @property
    def text(self) -> bool:
        return self.kind == "text"

    @property
    def width(self) -> int:
        return 32

    def write(self, raw: int, scale: float, reply: Response) -> ToySet:
        if self.kind != "number":
            raise ValueError("only a number field is written")
        value = str(scaled(raw, scale))
        if self.partner is None:
            return ToySet(f"SET {self.command} {self.index} {value}")
        partner = cast("tuple[str, ...]", reply)[self.partner]         # sent as the device holds it now
        return ToySet(f"SET {self.command} {self.index},{self.partner} {value},{partner}")

    def __str__(self) -> str:
        return f"{self.command} field {self.index}"


@dataclass(frozen=True, slots=True)
class ToyBlock(Block[ToyField]):
    """A block read by one query."""

    command: str = field(kw_only=True)
    absent: ClassVar[frozenset[int]] = frozenset({NAK})          # a NAK to an optional query: no such block

    def request(self) -> ToyQuery:
        return ToyQuery(self.command)

    def fits(self, reply: Response) -> bool:
        return isinstance(reply, tuple) and all(isinstance(item, str) for item in reply)

    def holds(self, at: ToyField) -> bool:
        return at.command == self.command

    def raw(self, reply: Response, at: ToyField, scale: float) -> int | str | None:
        fields = cast("tuple[str, ...]", reply)
        if at.index >= len(fields):
            return None
        found = fields[at.index]
        if at.kind == "text":
            return found
        if at.kind == "bits":
            return sum(1 << n for n, char in enumerate(found) if char == "1")
        return round(Decimal(found) / Decimal(str(scale)))


class ToyFrames(Frames):
    """`command\\r` out; `(f0 f1 …\\r`, `(ACK\\r` or `(NAK\\r` back."""

    def encode(self, request: Request, unit: int) -> bytes:
        text = request.command if isinstance(request, ToyQuery) else cast(ToySet, request).text
        return text.encode("ascii") + b"\r"

    def size(self, received: bytes) -> int | None:
        return received.index(b"\r") + 1 if b"\r" in received else None

    def decode(self, request: Request, unit: int, reply: bytes) -> Response:
        text = reply.rstrip(b"\r").decode("ascii")
        if text == "(NAK":
            raise Refused(NAK)
        if not text.startswith("("):
            raise Garbled(text)
        if isinstance(request, ToySet):
            if text != "(ACK":
                raise Garbled(text)
            return None
        return tuple(text[1:].split(" "))


class ToyText(Engine):
    kind = "toy_text"
    schema = Schema(block="command:str",
                    location="must be {number|text|bits: [command, index]} or {pair: [command, index, partner]}")
    block_type = ToyBlock
    requests = frozenset({ToyQuery, ToySet})
    frames = ToyFrames()

    def location(self, value: Any) -> ToyField | None:
        if not isinstance(value, dict) or len(value) != 1:
            return None
        (kind, spec), = value.items()
        sized = isinstance(spec, list) and len(spec) == (3 if kind == "pair" else 2)
        if kind not in ("number", "text", "bits", "pair") or not sized or not isinstance(spec[0], str) \
                or not all(isinstance(n, int) and n >= 0 for n in spec[1:]):
            return None
        return ToyField(spec[0], spec[1], partner=spec[2]) if kind == "pair" else ToyField(spec[0], spec[1], kind)


# ---------------------------------------------------------------- a transport with a link of its own

@dataclass(frozen=True, slots=True, kw_only=True)
class ToyLink(Link):
    transport: ClassVar[str] = "toy_loop"
    name: str = field(metadata=facts("host"))

    @property
    def endpoint(self) -> str:
        return f"toy://{self.name}"


class ToyInverter:
    """The device at the far end: fields per query, `SET command index[,partner] value[,value]` writes, NAK for an
    unknown query or a refused command."""

    def __init__(self, fields: dict[str, list[str]]) -> None:
        self.fields, self.sent, self.refused = fields, [], set()

    def answer(self, payload: bytes) -> bytes:
        text = payload.rstrip(b"\r").decode("ascii")
        self.sent.append(text)
        if text.startswith("SET "):
            _, command, indices, values = text.split(" ")
            if command in self.refused:
                return b"(NAK\r"
            for index, value in zip(indices.split(","), values.split(","), strict=True):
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
                       decode: Callable[[bytes], Response]) -> Response:
        reply = self._inverter.answer(payload)
        assert size(reply) == len(reply)
        return decode(reply)                     # its refusals and garbage come as PortErrors from CodecPort

    async def recycle(self) -> None:
        pass


class ToyLoop(Connector[ToyLink]):
    link = ToyLink
    diagnoses = MappingProxyType({
        LinkError.PROTOCOL: "toy_garbled", LinkError.IMPLAUSIBLE: "toy_garbled", LinkError.TIMEOUT: "toy_closed",
        LinkError.CONNECTION: "toy_closed", LinkError.CLOSED: "toy_closed", LinkError.PORT_MISSING: "toy_closed",
        LinkError.PORT_BUSY: "toy_closed", LinkError.PORT_ACCESS: "toy_closed"})
    silent = "toy_silent"

    def __init__(self, inverter: ToyInverter | None = None) -> None:
        self.inverter = inverter

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None

    @asynccontextmanager
    async def open(self, link: ToyLink, engine: Engine, host: Host, timing: LinkTiming) -> AsyncGenerator[Port]:
        assert self.inverter is not None and engine.frames is not None
        yield CodecPort(ToyCarrier(self.inverter), engine.frames, 1)


# ---------------------------------------------------------------- the mini documents and unit in the protocol's terms

def _family_document() -> dict[str, Any]:
    return next(doc for doc in MINI_DOCUMENTS.values() if doc["kind"] == "family")


def _where() -> dict[int, tuple[str, int]]:
    """Each mini register as (query, field): every block a query, every register of it a field of the reply."""
    family = _family_document()
    return {item["start"] + i: (item["key"].upper(), i)
            for item in (*family["identity"]["blocks"], *family["blocks"], *family.get("probe_blocks", ()))
            for i in range(item["count"])}


def _address(at: dict[str, Any]) -> int:
    (_, spec), = at.items()
    return spec[0] if isinstance(spec, list) else spec


def _toy_documents() -> dict[str, dict[str, Any]]:
    """The mini family and model, every block a query and every register location a field of its reply; the bulk
    charge voltage set in a pair with the float charge voltage; a NAK means the value was refused."""
    docs = copy.deepcopy(MINI_DOCUMENTS)
    family, where = next(doc for doc in docs.values() if doc["kind"] == "family"), _where()
    for item in (*family["identity"]["blocks"], *family["blocks"], *family.get("probe_blocks", ())):
        item["command"] = item["key"].upper()
        del item["start"], item["count"]
    specs = {spec["key"]: spec for spec in (*family["channels"], *family["settings"])}
    for spec in specs.values():
        spec["at"] = {"number": list(where[_address(spec["at"])])}
    partner = specs["float_charge_voltage"]["at"]["number"][1]
    specs["bulk_charge_voltage"]["at"] = {"pair": [*specs["bulk_charge_voltage"]["at"]["number"], partner]}
    for word in family.get("status_words", ()):
        word["at"] = {"bits": list(where[_address(word["at"])])}
    family["identity"]["fields"] = {name: {"text" if "ascii" in at else "number": list(where[_address(at)])}
                                    for name, at in family["identity"]["fields"].items()}
    family.pop("never_write", None)
    family.update(engine="toy_text", transports=["toy_loop"], link={}, exceptions={str(NAK): "value"},
                  timing={**family["timing"], "transport_allowance_s": {"toy_loop": 0.5}})
    return docs


def _inverter() -> ToyInverter:
    """The mini unit: each register a field, a scaled one written in engineering units with its scale's decimals; the
    serial as text, the warning word as a string of bits (bit 4, overload), and no PV block (a NAK)."""
    family, where = _family_document(), _where()
    fields = {item["key"].upper(): [str(MINI_REGISTERS.get(item["start"] + i, 0)) for i in range(item["count"])]
              for item in (*family["identity"]["blocks"], *family["blocks"], *family.get("probe_blocks", ()))}
    for spec in (*family["channels"], *family["settings"]):
        address = _address(spec["at"])
        command, index = where[address]
        fields[command][index] = str(scaled(MINI_REGISTERS.get(address, 0), spec.get("scale", 1.0)))
    fields["ID_SERIAL"][0] = MINI_SERIAL
    fields["STATUS"] = ["0", "0000100000000000"]
    del fields["PV"]
    return ToyInverter(fields)


EXTENSIONS = Extensions.of(engines=(ToyText(),), transports=(ToyLoop(), Collector()))   # the shipped byte link too


@pytest.fixture(scope="module")
def catalogue() -> Any:
    return build_catalogue(_toy_documents(), EXTENSIONS)


def _identity(model: Profile) -> Identity:
    """The identity of the model's own unit: the lowest match value of every match field."""
    return Identity(MINI_SERIAL, MappingProxyType({name: min(values) for name, values in model.match.items()}))


def _ctx(model: Profile, **options: Any) -> Any:
    facts_ = InstallFacts(has_pv=True)
    view = EntryView(MINI_SERIAL, ToyLink(name="bench"), "mini_v1", model.id, _identity(model), facts_)
    return make_ctx(model, SupportLevel.FULL, view, effective({**defaults(model, facts_), **options}, model),
                    TIMING, timezone.utc, ToyLoop.opening_s)


def _spawn(coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
    return asyncio.get_running_loop().create_task(coro, name=name)


async def _shell(model: Profile, inverter: ToyInverter, clock: FakeClock, **options: Any) -> DeviceShell:
    """The runtime of the model's unit over the toy link, as setup builds it, after one poll."""
    ctx = _ctx(model, **options)
    now = clock.now()
    port = await ToyLoop(inverter).open(ToyLink(name="bench"), ToyText(), cast(Host, None), TIMING).__aenter__()
    shell = DeviceShell(ops=CORE_OPS, ctx=ctx, port=port, clock=clock, sink=Sink(),
                        initial=bootstrap(None, ctx, _identity(model), now, clock.local_day(now.wall)),
                        spawn=_spawn, endpoint=EndpointRecord())
    await run(clock, shell.async_poll_cycle())
    clock.advance(ctx.options.live_interval_s)
    return shell


def _write(key: str, value: float | str, clock: FakeClock) -> WriteRequest:
    return WriteRequest(f"toy-{key}", key, value, Actor.ADMIN, None, clock.now())


# ---------------------------------------------------------------- the checks

def test_the_catalogue_reads_the_protocol_s_own_documents(catalogue: Any) -> None:
    model = catalogue.models["mini_3000"]
    assert model.engine == "toy_text" and model.transports == frozenset({"toy_loop"})
    assert all(isinstance(block, ToyBlock) for block in model.every_block)
    assert model.channels["grid_voltage"].at == ToyField("LIVE", 1) and model.channels["grid_voltage"].block == "live"
    assert model.settings["bulk_charge_voltage"].at == ToyField("CONFIG", 4, partner=5)
    assert model.identity.fields["serial"].block == "id_serial" and model.unwritable == frozenset()


_SCHEMA_KINDS = {"int": "int", "str": "str", "float": "num", "bool": "bool"}   # annotation -> field-reference kind


def _replies(registry: str, profile: Profile) -> dict[str, Response]:
    """A fitting reply of every block of a profile: the toy unit's, or a shipped fixture's."""
    if registry == "toy":
        fields = _inverter().fields
        return {block.key: tuple(fields[cast(ToyBlock, block).command]) for block in profile.every_block
                if cast(ToyBlock, block).command in fields}
    return responses(profile, fixtures_of(profile)[0])


def _written_raw(profile: Profile, key: str) -> int:
    """A raw a written setting's policy allows: its range's least, or its first value's."""
    spec = profile.settings[key]
    assert spec.write is not None
    if spec.write.range is not None:
        return spec.write.range.min
    found = profile.enums[cast(str, spec.enum)].raw(cast("tuple[str, ...]", spec.write.values)[0])
    assert found is not None
    return found


@pytest.mark.parametrize("registry", ["toy", "shipped"])
def test_every_engine_s_values_keep_the_contract(catalogue: Any, registry: str) -> None:
    """A location's `text` and `width` are a bool and an int (properties, not fields); a block type's own fields are
    exactly the ones its engine's schema names, with their kinds; every request a block or a written setting makes
    is one the engine says it sends."""
    extensions, profiles = (EXTENSIONS, catalogue.models.values()) if registry == "toy" else (
        SHIPPED, shipped_catalogue().models.values())
    shared = {item.name for item in dataclasses.fields(Block)}
    for engine in extensions.engines.values():
        own = {item.name: _SCHEMA_KINDS.get(str(item.type), str(item.type))
               for item in dataclasses.fields(engine.block_type) if item.name not in shared}
        declared = (item.split(":") for item in engine.schema.block.split())
        assert own == {name: kind.rstrip("?") for name, kind in declared}, engine.kind
    for profile in profiles:
        engine, replies = extensions.engines[profile.engine], _replies(registry, profile)
        located = [*profile.channels.values(), *profile.settings.values(), *profile.status,
                   *profile.identity.fields.values()]
        assert all(type(spec.at.text) is bool and type(spec.at.width) is int for spec in located), profile.id
        assert all(type(block.request()) in engine.requests for block in profile.every_block), profile.id
        written = [(key, spec) for key, spec in profile.settings.items() if spec.write is not None]
        assert all(type(spec.at.write(_written_raw(profile, key), spec.scale, replies[spec.block])) in engine.requests
                   for key, spec in written), profile.id


@pytest.mark.parametrize("registry", ["toy", "shipped"])
def test_a_link_field_name_means_one_thing_across_the_transports(registry: str) -> None:
    """A link field's name is one key of the entry data, of the families' link defaults and of the forms: one kind,
    and one role as a family value, across every transport; never the form's section nor an entry key of its own."""
    reserved = {SECTION, DATA_TRANSPORT, DATA_FAMILY_ID, DATA_PROFILE_ID, DATA_IDENTITY, DATA_HAS_PV}
    seen: dict[str, tuple[str, bool]] = {}
    for transport in (EXTENSIONS if registry == "toy" else SHIPPED).transports.values():
        for name, facts_ in transport.link.fields():
            assert name not in reserved, (transport.kind, name)
            assert seen.setdefault(name, (facts_.kind, facts_.family == "value")) == (
                facts_.kind, facts_.family == "value"), (transport.kind, name)


def test_the_shipped_collector_carries_the_new_protocol() -> None:
    """A byte link carries any engine with frames: the toy family offers the shipped collector too, its link
    defaults giving the inverter's address behind it."""
    docs = _toy_documents()
    family = next(doc for doc in docs.values() if doc["kind"] == "family")
    family.update(transports=["toy_loop", "collector"], link={"device_id": 1, "tcp_ports": {"collector": 8899}},
                  timing={**family["timing"], "transport_allowance_s": {"toy_loop": 0.5, "collector": 0.5}})
    assert build_catalogue(docs, EXTENSIONS).families["mini_v1"].transports == frozenset({"toy_loop", "collector"})
    assert Collector().carries(ToyText())


def test_the_catalogue_applies_the_protocol_s_rules_and_the_transport_s() -> None:
    docs = _toy_documents()
    family = next(doc for doc in docs.values() if doc["kind"] == "family")
    family["channels"][0]["at"] = {"register": 7}
    family["transports"] = ["toy_loop", "serial"]
    found = problems(docs, EXTENSIONS)
    assert any("V1 document.channels.mode.at: must be {number|text|bits: [command, index]}" in p for p in found)
    assert any("'serial' is not one of toy_loop" in p for p in found)


async def test_the_probe_identifies_the_unit_through_the_new_engine_and_transport(catalogue: Any) -> None:
    family, transport = catalogue.families["mini_v1"], ToyLoop(_inverter())
    planned = plan(family, tuple(block.key for block in family.identity.blocks))
    async with transport.open(ToyLink(name="bench"), ToyText(), cast(Host, None), TIMING) as port:
        results = await run_sequence(port, planned, FakeClock(), quiet_s=1.0, endpoint=EndpointRecord(),
                                     plausible=partial(plausible, family))
    reading = classify({r.key: r.response for r in results if isinstance(r, TxOk)}, family)
    assert reading is not None and reading.kind == ReadingKind.VALID and reading.identity.serial == MINI_SERIAL
    found = probe_outcome([(family.id, results, reading)], catalogue, transport, frozenset())
    assert (found.kind, found.resolution.profile_id) == ("ok", "mini_3000")


async def test_a_cycle_reads_records_and_decodes_through_the_new_engine(catalogue: Any) -> None:
    model = catalogue.models["mini_3000"]
    ctx = _ctx(model)
    identity = IdentityState(IdentityKind.CONFIRMED, _identity(model), next_read_mono=START.mono + 3600)
    state = make_state(model, link=LinkState(LinkKind.UP, session=1), identity=identity)
    planned = plan(model, tuple(block.key for block in model.blocks))
    async with ToyLoop(_inverter()).open(ToyLink(name="bench"), ToyText(), cast(Host, None), TIMING) as port:
        results = await run_sequence(port, planned, FakeClock(), quiet_s=1.0, endpoint=EndpointRecord(),
                                     plausible=partial(plausible, model))
    snapshot, _ = reduce_cycle(state, results, START, DAY, ctx, EndpointView(0, START.mono))   # the same session
    assert snapshot.state.values["grid_voltage"] == scaled(MINI_REGISTERS[101], 0.1)          # its decimals kept
    assert snapshot.state.settings["bulk_charge_voltage"] == MINI_REGISTERS[204]               # the raw, 0.1 V units
    assert snapshot.state.requests[0].request == ToyQuery("LIVE")
    assert snapshot.state.blocks["pv"].kind.value == "unsupported"         # its NAK: the block's absent refusal
    assert snapshot.state.status["warning"] == 1 << 4


async def test_a_write_goes_out_in_the_protocol_s_terms_and_reads_back(catalogue: Any) -> None:
    model, inverter, clock = catalogue.models["mini_3000"], _inverter(), FakeClock()
    shell = await _shell(model, inverter, clock, **{OPT_CONTROL_LEVEL: str(ControlLevel.OWNER)})
    result = await run(clock, shell.async_write(_write("output_source_priority", "uti", clock)))
    assert (result.verdict, result.old, result.final) == (Verdict.CONFIRMED, 1, 0)
    assert [text for text in inverter.sent if text.startswith("SET")] == ["SET CONFIG 1 0"]


async def test_a_paired_setter_sends_its_partner_as_the_pre_read_found_it(catalogue: Any) -> None:
    """The setting's location makes the request from the fresh reply of its own block (PI18's MCHGV<bulk>,<float>)."""
    model, inverter, clock = catalogue.models["mini_3000"], _inverter(), FakeClock()
    shell = await _shell(model, inverter, clock, **{OPT_CONTROL_LEVEL: str(ControlLevel.EXPERT),
                                                     OPT_CHARGE_VOLTAGE_MAX_V: 29.0})
    result = await run(clock, shell.async_write(_write("bulk_charge_voltage", 28.8, clock)))
    float_now = inverter.fields["CONFIG"][5]
    assert (result.verdict, result.final) == (Verdict.CONFIRMED, 288)
    assert [text for text in inverter.sent if text.startswith("SET")] == [f"SET CONFIG 4,5 28.8,{float_now}"]


async def test_a_refused_write_is_rejected_by_the_family_s_meaning_and_locks_nothing(catalogue: Any) -> None:
    """A NAK is the protocol's refusal 1, which the family says means «the value was refused»: rejected, no lock."""
    model, inverter, clock = catalogue.models["mini_3000"], _inverter(), FakeClock()
    shell = await _shell(model, inverter, clock, **{OPT_CONTROL_LEVEL: str(ControlLevel.OWNER)})
    inverter.refused.add("CONFIG")
    result = await run(clock, shell.async_write(_write("output_source_priority", "uti", clock)))
    assert (result.verdict, result.reject_meaning, result.exception_code) == (Verdict.REJECTED, RejectMeaning.VALUE,
                                                                              NAK)
    assert shell.snapshot.state.locks["output_source_priority"].kind == LockKind.UNLOCKED


def test_the_transport_brings_its_form_texts_and_diagnoses() -> None:
    transport = ToyLoop()
    link = transport.from_form({"name": " bench "})
    assert link == ToyLink(name="bench") and ToyLink.parse(link.data()) == link and link.endpoint == "toy://bench"
    assert (transport.kind, transport.address_field, link.form_values()) == ("toy_loop", "name", {"name": "bench"})
    assert extension_keys([transport]) >= {"config.step.toy_loop", "config.step.user.menu_options.toy_loop",
                                           "config.error.toy_silent"}
    shared = {str(error) for error in FlowError}
    for error in LinkError:
        for seen in (False, True):
            assert transport.diagnose(error, frame_seen=seen) in transport.errors | shared
    with pytest.raises(EntryError):
        ToyLink.parse({"transport": "toy_loop"})


def test_the_shipped_engine_is_unknown_to_the_new_registry() -> None:
    """The registry is the only place the engines meet: a Modbus family is no document of these extensions."""
    found = problems(MINI_DOCUMENTS, EXTENSIONS)
    assert any("V1 document.engine: names no engine" in p for p in found)


def test_the_support_matrix_renders_the_new_protocol_s_family(catalogue: Any) -> None:
    """The generator CI runs shows a family through its engine's locations and the link defaults it has."""
    spec = importlib.util.spec_from_file_location("gen_support_matrix", ROOT / "tools" / "gen_support_matrix.py")
    assert spec is not None and spec.loader is not None
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    page = tool.full(catalogue, {doc["id"]: doc for doc in _toy_documents().values()}, tool._names())
    assert "Probe order 90 · transports: toy_loop." in page
    assert "`serial` ID_SERIAL field 0" in page and "mini_3000" in page
