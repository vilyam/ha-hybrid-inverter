"""One loaded entry's runtime, and the glue's errors, actors, catalogue and export (DEVELOPING §3.9, §8, §10.3)."""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.util import dt as dt_util
from homeassistant.util.uuid import random_uuid_hex

from .const import DOMAIN
from .core.canon import SERIAL
from .core.catalogue import build_catalogue
from .core.diagnostics import mask_serial
from .core.entry import EntryError, parse_entry
from .core.effects import Clock
from .core.guard import decode_setting
from .core.i18n import fmt_setting, lcd_program, verdict_key
from .core.identity import resolve
from .core.profile import Catalogue, Profile
from .core.specs import EntitySpec
from .core.state import ActionResult, Ctx, EntryView, Identity, IssueState, Snapshot, WriteRequest, WriteResult
from .core.types import ActionKind, Actor, Instant, Outcome, SupportLevel, Verdict
from .extensions import EXTENSIONS
from .shell.catalogue_files import read_profile_documents
from .shell.device import DeviceShell

if TYPE_CHECKING:
    from .coordinator import InverterCoordinator
    from .store import StatePersistence

_LOGGER = logging.getLogger(__name__)
_PROFILES = Path(__file__).parent / "profiles"
_CATALOGUE = "catalogue"            # hass.data[DOMAIN][_CATALOGUE]: read once per HA process


def ha_error[E: HomeAssistantError](cls: type[E], key: str, placeholders: Mapping[str, str] | None = None) -> E:
    """The only constructor of the glue's HA errors: our translation domain and a key (INV16)."""
    return cls(translation_domain=DOMAIN, translation_key=key,
               translation_placeholders=None if placeholders is None else dict(placeholders))


@dataclass(slots=True)
class InverterRuntime:
    """The objects of one loaded entry (a mutable holder); the flows and repairs reach it through live_runtime."""

    catalogue: Catalogue
    ctx: Ctx
    shell: DeviceShell
    coordinator: InverterCoordinator
    persistence: StatePersistence
    specs: tuple[EntitySpec, ...]
    device_info: DeviceInfo
    issue_states: dict[str, IssueState]
    clock: Clock

    async def async_write_entity(self, spec: EntitySpec, value: float | str | bool, context: Context) -> None:
        """Write a control entity's setting for the context's user; raise the verdict's translated error (§8.1)."""
        actor, user_id = await resolve_actor(self.coordinator.hass, context)
        request = WriteRequest(random_uuid_hex(), spec.write or spec.key, value, actor, user_id, self.clock.now())
        raise_for(await self.shell.async_write(request), self.ctx.profile)

    async def async_run_action(self, action: ActionKind, *, key: str | None = None,
                               counters: frozenset[str] = frozenset(), actor: Actor = Actor.ADMIN) -> ActionResult:
        """Run an options action; the result names its outcome key and the outcome's values (§10.3)."""
        if action == ActionKind.UNLOCK_SETTING:
            return self.shell.unlock(key or "", actor)
        if action == ActionKind.RESET_ENERGY:
            return self.shell.reset_energy(counters)
        if action == ActionKind.EXPORT_SETTINGS:
            return await self._async_export()
        result = await self.shell.async_action(action)
        same = action == ActionKind.REPROBE_IDENTITY and result.outcome == Outcome.SAME
        if same and (newer := self._newer_profile()):
            return _outcome(action, Outcome.NEWER_PROFILE, profile=newer)
        return result

    def _newer_profile(self) -> str | None:
        """The profile the catalogue resolves the re-read identity to, when this runtime runs another one."""
        identity = Identity.of({SERIAL: self.ctx.serial, **self.shell.snapshot.state.identity_values})
        found = resolve(identity, self.catalogue, self.ctx.profile.family_id).profile_id
        running = None if self.ctx.support == SupportLevel.UNSUPPORTED else self.ctx.profile.id
        return found if found not in (None, running) else None

    async def _async_export(self) -> ActionResult:
        """Write the settings export into the entry's folder (in the executor); the outcome gives its path."""
        if self.shell.closing:
            return ActionResult.not_loaded(ActionKind.EXPORT_SETTINGS)
        hass, now = self.coordinator.hass, self.clock.now()
        name = f"settings-{dt_util.utc_from_timestamp(now.wall).strftime('%Y%m%dT%H%M%SZ')}.json"
        path = export_folder(hass, self.coordinator.config_entry.entry_id) / name
        try:
            await hass.async_add_executor_job(_write_json, path, export_settings(self.shell.snapshot, self.ctx, now))
        except OSError:
            _LOGGER.exception("Writing the settings export %s failed", path)
            return _outcome(ActionKind.EXPORT_SETTINGS, Outcome.FAILED)
        return _outcome(ActionKind.EXPORT_SETTINGS, Outcome.OK, path=str(path))


type InverterConfigEntry = ConfigEntry[InverterRuntime]


def read_entry(entry: ConfigEntry) -> EntryView:
    """An entry's data read back; EntryError for an entry without its unique id (the serial) or with damaged data."""
    if not entry.unique_id:
        raise EntryError("the entry has no unique id")
    return parse_entry(entry.data, entry.unique_id, EXTENSIONS.transports)


def entry_view(entry: ConfigEntry) -> EntryView | None:
    """An entry's data read back, or None when it is unusable (Reconfigure is then its way out)."""
    with suppress(EntryError):
        return read_entry(entry)
    return None


def live_runtime(entry: ConfigEntry) -> InverterRuntime | None:
    """The entry's current LOADED runtime, or None; the flows and repairs call it at every step."""
    return entry.runtime_data if entry.state is ConfigEntryState.LOADED else None


async def resolve_actor(hass: HomeAssistant, context: Context | None) -> tuple[Actor, str | None]:
    """Who asks: SYSTEM without a user (automations, bridges) or for a system-generated one (an add-on through the
    Supervisor, an admin as HA builds it), else ADMIN or USER by the user's admin flag."""
    user_id = None if context is None else context.user_id
    if user_id is None:
        return Actor.SYSTEM, None
    user = await hass.auth.async_get_user(user_id)
    if user is not None and user.system_generated:
        return Actor.SYSTEM, user_id
    return (Actor.ADMIN if user is not None and user.is_admin else Actor.USER), user_id


def raise_for(result: WriteResult, profile: Profile) -> None:
    """Return for a confirmed or skipped write; raise the verdict's translated error otherwise (DEVELOPING §8.6)."""
    key = verdict_key(result)
    if key is None:
        return
    if result.verdict == Verdict.REFUSED:
        raise ha_error(ServiceValidationError, key, None if result.refusal is None else result.refusal.placeholders)
    spec = profile.settings[result.key]
    raise ha_error(HomeAssistantError, key, {"requested": fmt_setting(spec, result.requested, profile.enums),
                                             "final": fmt_setting(spec, result.final, profile.enums),
                                             "program": lcd_program(spec)})


async def async_catalogue(hass: HomeAssistant) -> Catalogue:
    """The catalogue of the shipped profiles, read once per HA process in the executor; raises CatalogueError."""
    cache = hass.data.setdefault(DOMAIN, {})
    if _CATALOGUE not in cache:
        documents = await hass.async_add_executor_job(read_profile_documents, _PROFILES)
        cache[_CATALOGUE] = build_catalogue(documents, EXTENSIONS)
    return cache[_CATALOGUE]


def export_folder(hass: HomeAssistant, entry_id: str) -> Path:
    """The entry's own folder for the settings exports; it is removed with the entry."""
    return Path(hass.config.path(DOMAIN, entry_id))


def export_settings(snap: Snapshot, ctx: Ctx, now: Instant) -> dict[str, Any]:
    """The settings export: every setting the snapshot holds, decoded, with its raw value, location, program and source."""
    profile, settings = ctx.profile, {}
    for key, spec in profile.settings.items():
        if (raw := snap.state.settings.get(key)) is None:
            continue
        shown, extra = decode_setting(spec, raw, profile.enums)
        write = spec.write
        settings[key] = {"value": shown, **extra, "raw": raw, **ctx.engine.where(spec.at), "block": spec.block,
                         "lcd_program": None if write is None else write.lcd_program,
                         "verified": None if write is None else write.verified}
    return {"profile": profile.id, "version": profile.version, "serial": mask_serial(ctx.serial),
            "exported_at": dt_util.utc_from_timestamp(now.wall).isoformat(), "settings": settings}


def _outcome(action: ActionKind, outcome: Outcome, **values: str) -> ActionResult:
    return ActionResult(action, outcome, MappingProxyType(values))


def _write_json(path: Path, document: Mapping[str, Any]) -> None:
    """Write one JSON document, creating its folder (blocking: run it in the executor)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
