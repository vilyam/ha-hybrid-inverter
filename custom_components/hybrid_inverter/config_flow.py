"""The config flow (DEVELOPING §6.11, §10.1) and Reconfigure (DEVELOPING §6.12, §10.2) of a hybrid inverter.

Both pick a transport, fill its form and probe the inverter (reads only) in a progress step; a result step that
renders nothing dispatches the outcome. The config flow creates the entry with every option stored (INV21).
Reconfigure probes next to the loaded entry and changes it only on success, through Home Assistant's
update-reload-abort, so no step unloads an entry (INV24).
"""
from __future__ import annotations

import asyncio
import logging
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
from .core.entry import entry_data
from .core.flow import ProbeOutcome
from .core.i18n import (ABORT_DIFFERENT_INVERTER, ABORT_UNSUPPORTED, NO_VALUE, PROBE_PROGRESS, UNSUPPORTED_MENU,
                        confirm_variant, flow_error_key, fmt_number)
from .core.identity import rated_power
from .core.keys import DATA_HAS_PV
from .core.options import defaults
from .core.profile import CatalogueError, Profile
from .core.state import EntryView, Identity, InstallFacts
from .core.transport import Link
from .core.types import FlowError
from .extensions import EXTENSIONS
from .flow_forms import async_probe, error_placeholders, transport_schema
from .shell.connect import Connector, LinkRefused
from .options_flow import InverterOptionsFlow
from .runtime import async_catalogue, entry_view

_LOGGER = logging.getLogger(__name__)
_TRANSPORTS = list(EXTENSIONS.transports)          # the menu, in the composition root's order
_RESULT_STEP = {"probe": "probe_result", "r_probe": "r_result"}
_HAS_PV = True                         # the confirm step's prefill; an owner without panels unticks it
_UNKNOWN = ProbeOutcome("failed", FlowError.UNKNOWN, None, None, None, None)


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
        self._transport: Connector[Any] = EXTENSIONS.transports[_TRANSPORTS[0]]
        self._hints: tuple[str, ...] = ()               # the addresses a setup's search found for the address field
        self._entered: dict[str, Any] | None = None     # the submitted form, shown again with an error
        self._link: Link | None = None                  # the link the probe reads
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

    async def _form(self, kind: str, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show a transport form, or check what was submitted and start the probe."""
        transport = self._transport = EXTENSIONS.transports[kind]
        if user_input is None:
            own = self._own_view()
            same = own is not None and own.link.transport == kind
            # the setup of a transport that searches does so once; a Reconfigure leaves the running entry alone
            if transport.searches and self.source != SOURCE_RECONFIGURE:
                self._hints = await self._discovered(transport)
            return await self._show_form(own.link.form_values() if own is not None and same else None)
        try:
            link = transport.from_form(user_input)
        except ValueError:                                 # the field the form asks for the address
            return await self._show_form(user_input,
                                         {transport.address_field: flow_error_key(FlowError.INVALID_ADDRESS)})
        try:                                               # checked on this host, made stable (F3, F4)
            link = await EXTENSIONS.transport_of(link).prepare(link, ha_port.probe_host(self.hass))
        except LinkRefused as err:
            return await self._show_form(user_input, {err.field: flow_error_key(err.error)}, link)
        self._entered, self._link, self._task = user_input, link, None
        return await (self.async_step_r_probe() if self.source == SOURCE_RECONFIGURE else self.async_step_probe())

    async def _show_form(self, values: dict[str, Any] | None, errors: dict[str, str] | None = None,
                         link: Link | None = None, code: int | None = None) -> ConfigFlowResult:
        """The transport form again with the values kept; what another entry on its endpoint fixes wins (§7.6)."""
        others = [view.link for view in self._views()]
        shared = None if link is None else EXTENSIONS.transport_of(link).prefill(link, others)
        if values is not None and shared is not None:
            values = shared.form_values()
        schema = transport_schema(self._transport, values, await self._link_defaults(), self._hints)
        return self.async_show_form(step_id=self._transport.kind, data_schema=schema, errors=errors,
                                    description_placeholders=error_placeholders(link, code, self._transport))

    async def _discovered(self, transport: Connector[Any]) -> tuple[str, ...]:
        """What the transport finds on the network for its form, without the addresses other entries already use."""
        taken = {getattr(view.link, transport.address_field, None) for view in self._views()}
        found = await transport.discover(ha_port.probe_host(self.hass), await self._link_defaults())
        return tuple(address for address in found if address not in taken)

    async def _link_defaults(self) -> dict[str, Any]:
        """The link fields the families agree on; none when the profile files are damaged (the probe then reports
        `unknown`, and the log has the cause)."""
        try:
            catalogue = await async_catalogue(self.hass)
        except CatalogueError:
            return {}
        return self._transport.defaults(catalogue.families.values())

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
            return self.async_show_progress(step_id=step_id, progress_action=PROBE_PROGRESS, progress_task=self._task)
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
        self._abort_if_unique_id_mismatch(reason=ABORT_DIFFERENT_INVERTER)
        if found.kind == "unsupported":
            return self.async_abort(reason=ABORT_UNSUPPORTED)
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
        return self.async_show_menu(step_id="unsupported", menu_options=list(UNSUPPORTED_MENU),
                                    description_placeholders=await self._identity_values())

    async def async_step_add_for_diagnostics(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """An entry with the family pin and no profile: it loads with only the link sensor (F12)."""
        return await self._create(InstallFacts(_HAS_PV))

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Nothing is added (F13)."""
        return self.async_abort(reason=ABORT_UNSUPPORTED)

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
                "port": self._link.endpoint}


# one form step per registered transport, shared by the config flow and Reconfigure (HA calls async_step_<kind>)
for _kind in _TRANSPORTS:
    setattr(InverterConfigFlow, f"async_step_{_kind}", partialmethod(InverterConfigFlow._form, _kind))
