"""The config flow (DEVELOPING §6.11, §10.1) and Reconfigure (DEVELOPING §6.12, §10.2) of a hybrid inverter.

Both pick a transport, fill its form and probe the inverter (reads only) in a progress step; a result step that
renders nothing dispatches the outcome. The config flow creates the entry with every option stored (INV21).
Reconfigure probes next to the loaded entry and changes it only on success, through Home Assistant's
update-reload-abort, so no step unloads an entry (INV24).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from functools import partialmethod
from typing import Any

import probatio
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.selector import BooleanSelector

from . import ha_port
from .const import DOMAIN
from .core.canon import CANON, MODEL_CODE, VARIANT
from .core.catalogue import profile_of
from .core.diagnostics import mask_serial
from .core.entry import entry_data, link_defaults, prefill
from .core.flow import ProbeOutcome
from .core.i18n import NO_VALUE, confirm_variant, flow_error_key, fmt_number
from .core.identity import rated_power
from .core.keys import DATA_HAS_PV, DATA_HOST, DATA_PORT
from .core.options import defaults
from .core.profile import CatalogueError, Profile
from .core.state import EntryView, Identity, InstallFacts, LinkSpec, endpoint_key
from .core.types import FlowError, TransportKind
from .flow_forms import async_probe, error_placeholders, form_values, link_from_input, transport_schema
from .options_flow import InverterOptionsFlow
from .runtime import async_catalogue, entry_view

_LOGGER = logging.getLogger(__name__)
_TRANSPORTS = [str(transport) for transport in TransportKind]
_UNSUPPORTED_MENU = ["add_for_diagnostics", "finish"]
_RESULT_STEP = {"probe": "probe_result", "r_probe": "r_result"}
_HAS_PV = True                         # the confirm step's prefill; an owner without panels unticks it
_UNKNOWN = ProbeOutcome("failed", FlowError.UNKNOWN, None, None, None, None)


def _local(link: LinkSpec) -> bool:
    """A device path of this host (no URL): the presence check and the by-id alias apply (F3, F4)."""
    return link.transport == TransportKind.SERIAL and "://" not in (link.port or "")


def _model_name(profile: Profile, identity: Identity) -> str:
    """The profile's model name with its identity placeholders filled."""
    return profile.naming.filled(identity.flat()).model


def _shown(identity: Identity, field: str) -> str:
    value = identity.fields.get(field)
    return NO_VALUE if value is None else str(value)


def _rated_power(profile: Profile, identity: Identity) -> str:
    """The rated power with its unit: the identity's, else the model's hardware; «—» when neither says it."""
    value = rated_power(identity, profile)
    return NO_VALUE if value is None else f"{fmt_number(value, 0)} {CANON['output_power'].unit}"


class InverterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add an inverter (F1-F19 of `core/tables.py`) or change its connection (R1-R12)."""

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Start on the serial form with nothing probed."""
        self._transport = TransportKind.SERIAL
        self._entered: dict[str, Any] | None = None     # the submitted form, shown again with an error
        self._link: LinkSpec | None = None              # the link the probe reads
        self._task: asyncio.Task[ProbeOutcome] | None = None
        self._found = _UNKNOWN                          # the dispatched outcome: confirm and F12 create from it

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> InverterOptionsFlow:
        """The options hub of an entry."""
        return InverterOptionsFlow()

    # ----- the transport menus (F1, R1) and forms (F2-F4, R2-R3)
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """How the inverter is connected."""
        return self.async_show_menu(step_id="user", menu_options=_TRANSPORTS)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """How the inverter is connected now; the entry keeps running meanwhile."""
        return self.async_show_menu(step_id="reconfigure", menu_options=_TRANSPORTS)

    async def _form(self, transport: TransportKind, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show a transport form, or check what was submitted and start the probe."""
        self._transport = transport
        if user_input is None:
            own = self._own_view()
            same = own is not None and own.link.transport == transport
            return await self._show_form(form_values(own.link) if same else None)
        try:
            link = link_from_input(transport, user_input)
        except ValueError:                                 # the field the form asks for the address
            field = DATA_PORT if transport == TransportKind.SERIAL else DATA_HOST
            return await self._show_form(user_input, {field: flow_error_key(FlowError.INVALID_ADDRESS)})
        if _local(link):
            if not await ha_port.async_port_present(self.hass, link.port):
                return await self._show_form(user_input, {DATA_PORT: flow_error_key(FlowError.PORT_MISSING)}, link)
            link = replace(link, port=await ha_port.async_canonical_port(self.hass, link.port))
        self._entered, self._link, self._task = user_input, link, None
        return await (self.async_step_r_probe() if self.source == SOURCE_RECONFIGURE else self.async_step_probe())

    # one form per transport, shared by the config flow and Reconfigure
    async_step_serial = partialmethod(_form, TransportKind.SERIAL)
    async_step_rtu_over_tcp = partialmethod(_form, TransportKind.RTU_OVER_TCP)
    async_step_modbus_tcp = partialmethod(_form, TransportKind.MODBUS_TCP)
    async_step_collector = partialmethod(_form, TransportKind.COLLECTOR)

    async def _show_form(self, values: dict[str, Any] | None, errors: dict[str, str] | None = None,
                         link: LinkSpec | None = None, code: int | None = None) -> ConfigFlowResult:
        """The transport form again with the values kept; a shared serial port's line settings win (§7.6)."""
        shared = None if link is None or link.transport != TransportKind.SERIAL else prefill(self._views(), link.port)
        if values is not None and shared is not None:
            values = form_values(replace(shared, port=link.port, device_id=link.device_id))
        schema = transport_schema(self._transport, values, await self._link_defaults())
        return self.async_show_form(step_id=str(self._transport), data_schema=schema, errors=errors,
                                    description_placeholders=error_placeholders(link, code, self._transport))

    async def _link_defaults(self) -> dict[str, Any]:
        """The link fields the families agree on; none when the profile files are damaged (the probe then reports
        `unknown`, and the log has the cause)."""
        try:
            catalogue = await async_catalogue(self.hass)
        except CatalogueError:
            return {}
        return link_defaults(catalogue.families.values(), self._transport)

    def _views(self) -> list[EntryView]:
        """Every readable entry of ours: the line settings that a shared port keeps."""
        return [view for entry in self._async_current_entries(include_ignore=False) if (view := entry_view(entry))]

    def _own_view(self) -> EntryView | None:
        """The entry Reconfigure changes, read back; None in the config flow."""
        return entry_view(self._get_reconfigure_entry()) if self.source == SOURCE_RECONFIGURE else None

    # ----- the probe (F4-F5, R3-R4)
    async def async_step_probe(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The probe runs as the progress task; when it is done the flow moves on to its result."""
        return self._progress("probe")

    async def async_step_r_probe(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The same probe, next to the loaded entry."""
        return self._progress("r_probe")

    def _progress(self, step_id: str) -> ConfigFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._probe(), f"{DOMAIN} probe", eager_start=False)
        if not self._task.done():
            return self.async_show_progress(step_id=step_id, progress_action="probe", progress_task=self._task)
        return self.async_show_progress_done(next_step_id=_RESULT_STEP[step_id])

    async def _probe(self) -> ProbeOutcome:
        """The progress task: reads only; Reconfigure compares the serial itself, so it passes no serials."""
        own = self.source == SOURCE_RECONFIGURE
        serials = frozenset() if own else frozenset(filter(None, self._async_current_ids(include_ignore=False)))
        try:
            catalogue = await async_catalogue(self.hass)
            return await async_probe(self.hass, self._link, catalogue, serials, self.async_update_progress)
        except Exception:         # a bug behind the probe: the owner reads `unknown`, the log has the cause
            _LOGGER.exception("The probe of %s failed", self._link)
            return _UNKNOWN

    async def _again(self, found: ProbeOutcome) -> ConfigFlowResult:
        """Back to the form with the diagnosis and the values kept (F6, F7, R5)."""
        error = flow_error_key(found.error or FlowError.UNKNOWN)
        return await self._show_form(self._entered, {"base": error}, self._link, found.code)

    # ----- the results (F6-F10, R5-R8): they render nothing and dispatch the outcome
    async def async_step_probe_result(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The diagnosis (F6, F7), an entry that exists (F8), the unsupported menu (F9) or the confirm step (F10)."""
        found = self._found = self._task.result()
        if found.identity is None:
            return await self._again(found)
        await self.async_set_unique_id(found.identity.serial)
        self._abort_if_unique_id_configured()
        if found.kind == "unsupported":
            return await self.async_step_unsupported()
        return await self._confirm_form()

    async def async_step_r_result(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The diagnosis (R5), another inverter (R6), an unsupported one (R7), or the merge and a reload (R8)."""
        found = self._found = self._task.result()
        if found.identity is None:
            return await self._again(found)
        await self.async_set_unique_id(found.identity.serial)
        self._abort_if_unique_id_mismatch(reason="different_inverter")
        if found.kind == "unsupported":
            return self.async_abort(reason="unsupported")
        own, entry = self._own_view(), self._get_reconfigure_entry()
        facts = InstallFacts(_HAS_PV) if own is None else own.facts
        data = entry_data(self._link, found.identity, found.family_id, found.resolution.profile_id, facts)
        return self.async_update_reload_and_abort(entry, data_updates=data, title=await self._title(entry, own))

    async def _title(self, entry: ConfigEntry, own: EntryView | None) -> str:
        """The new profile's model name while the entry keeps the name it was given; a name the owner chose stays."""
        catalogue = await async_catalogue(self.hass)
        old = None if own is None else profile_of(catalogue, own.profile_id or own.family_id)
        if old is None or entry.title != _model_name(old, own.identity):
            return entry.title
        return _model_name(await self._profile(), self._found.identity)

    # ----- confirm (F10-F11) and unsupported (F12-F13)
    async def _confirm_form(self) -> ConfigFlowResult:
        schema = probatio.Schema({probatio.Required(DATA_HAS_PV, default=_HAS_PV): BooleanSelector()})
        return self.async_show_form(step_id=confirm_variant(self._found.resolution.support), data_schema=schema,
                                    description_placeholders=await self._identity_values())

    async def async_step_confirm_full(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add the inverter as found, with whether panels are connected (F11)."""
        if user_input is None:
            return await self._confirm_form()
        return await self._create(InstallFacts(user_input[DATA_HAS_PV]))

    # the confirm step of each support level (i18n.confirm_variant) is that one step
    async_step_confirm_monitor = async_step_confirm_experimental = async_step_confirm_full

    async def async_step_unsupported(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The values of an inverter we cannot serve yet, and what to send; add it for diagnostics or finish."""
        return self.async_show_menu(step_id="unsupported", menu_options=_UNSUPPORTED_MENU,
                                    description_placeholders=await self._identity_values())

    async def async_step_add_for_diagnostics(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """An entry with the family pin and no profile: it loads with only the link sensor (F12)."""
        return await self._create(InstallFacts(_HAS_PV))

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Nothing is added (F13)."""
        return self.async_abort(reason="unsupported")

    async def _profile(self) -> Profile:
        """The profile the outcome resolved: a model, or the family view."""
        found = self._found
        return profile_of(await async_catalogue(self.hass), found.resolution.profile_id or found.family_id)

    async def _create(self, facts: InstallFacts) -> ConfigFlowResult:
        """The entry: the link, the identity and the pins as data; every option stored explicitly (INV21)."""
        found, profile = self._found, await self._profile()
        data = entry_data(self._link, found.identity, found.family_id, found.resolution.profile_id, facts)
        return self.async_create_entry(title=_model_name(profile, found.identity), data=data,
                                       options=defaults(profile, facts))

    async def _identity_values(self) -> dict[str, str]:
        """The confirm and unsupported placeholders: values only, the serial masked."""
        found, profile = self._found, await self._profile()
        identity = found.identity
        return {"model_name": _model_name(profile, identity), "model_code": _shown(identity, MODEL_CODE),
                "variant": _shown(identity, VARIANT), "serial": mask_serial(identity.serial),
                "rated_power": _rated_power(profile, identity), "profile": profile.id,
                "port": endpoint_key(self._link)}
