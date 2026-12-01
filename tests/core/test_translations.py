"""The generated translations (DEVELOPING §12): parity, hassfest's rules, the texts the flows need, the generator."""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from custom_components.hybrid_inverter.core import i18n
from custom_components.hybrid_inverter.core.canon import CANON
from custom_components.hybrid_inverter.core.entities import build_specs
from custom_components.hybrid_inverter.core.state import InstallFacts, Refusal
from custom_components.hybrid_inverter.core.types import (ControlLevel, FlowError, IssueKind, LinkDownCause, LockReason,
                                                          RefusalReason, RejectMeaning, SupportLevel, Verdict)
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from tests.support.fixtures import shipped_catalogue

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "custom_components" / "hybrid_inverter"
PHRASES = ROOT / "tools" / "i18n"
# a uk text may equal its en text only when it is made of these codes, units and numbers (DEVELOPING §12.3)
CODES = {"UTI", "SBU", "SUB", "SOL", "SUF", "CSO", "SNU", "OSO", "APL", "APP", "UPS", "GEN", "GPB", "PGB", "PBG", "MKS",
         "PNG", "OPV", "PVF", "LI2", "LI4", "LIb", "AGM", "FLD", "PV", "SOC", "RS232", "RS485", "RJ45", "TTL", "Modbus",
         "TCP", "BMS", "LCD", "V", "A", "W", "Hz", "VA", "kWh", "C", "min", "s"}
VENDORS = ("anenji", "smg", "eybond", "voltronic", "pi30", "cvte", "jsdsolar", "maxhub", "easun")
CONNECTORS = ("rj45", "rj-45", "db9", "db-9", "usb-a")
LCD_PROGRAM = re.compile(r"\b(program|програм\w*)\s+\d", re.IGNORECASE)
# the English entity names are frozen: a new entity_id takes its object id from them (DEVELOPING §12.3 rule 4)
EN_NAMES = {
    "mode": "Mode", "grid": "Grid", "link": "Link", "fault": "Fault", "warning": "Warning", "faults": "Faults",
    "warnings": "Warnings", "battery_soc": "Battery SOC", "battery_charge_power": "Battery charge power",
    "battery_discharge_power": "Battery discharge power", "output_power": "Output power", "grid_power": "Grid power",
    "grid_since": "Grid state since", "grid_import_energy": "Grid import energy", "output_energy": "Output energy",
    "battery_charge_energy": "Battery charge energy", "battery_discharge_energy": "Battery discharge energy",
    "grid_event": "Grid event", "pv_power": "PV power", "pv_energy": "PV energy", "setting_change": "Setting change",
    "on_battery": "On battery", "grid_voltage": "Grid voltage", "grid_frequency": "Grid frequency",
    "output_voltage": "Output voltage", "battery_voltage": "Battery voltage", "battery_current": "Battery current",
    "battery_power": "Battery power", "output_source_priority": "Output source priority",
    "charger_source_priority": "Charger source priority", "max_charge_current": "Max charge current",
    "max_ac_charge_current": "Max grid charge current", "soc_back_to_grid": "Back to grid SOC",
    "soc_back_to_battery": "Back to battery SOC", "soc_cutoff": "Cut-off SOC", "grid_import_power": "Grid import power",
    "grid_export_power": "Grid export power", "fault_event": "Fault event", "warning_event": "Warning event",
}
SEND = {"en": (("photo", "label"), ("app",), ("diagnostics",)),
        "uk": (("фото", "наклейк"), ("застосунк",), ("діагностики",))}


def _load_tool(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"tool_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    """tools/gen_translations.py as a module."""
    return _load_tool("gen_translations")


@pytest.fixture(scope="module")
def files() -> dict[str, dict[str, Any]]:
    """The shipped translation files."""
    return {lang: json.loads((PACKAGE / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
            for lang in ("en", "uk")}


@pytest.fixture(scope="module")
def flat(tool: ModuleType, files: dict[str, dict[str, Any]]) -> dict[str, dict[tuple[str, ...], str]]:
    """Every leaf of each file, by path."""
    return {lang: dict(tool.leaves(tree)) for lang, tree in files.items()}


def _text(tree: dict[str, Any], dotted: str) -> str:
    node: Any = tree
    for part in dotted.split("."):
        node = node[part]
    return node


def test_the_generated_files_are_up_to_date(tool: ModuleType) -> None:
    """--check round trip: the generator writes exactly the shipped files and finds nothing to report."""
    for name, text in tool.outputs().items():
        assert (PACKAGE / name).read_text(encoding="utf-8") == text, name
    assert tool.main(["--check"]) == 0


def test_there_is_no_strings_json() -> None:
    """A custom integration ships translations only; strings.json and [%key:…%] references are not used."""
    assert not (PACKAGE / "strings.json").exists()
    assert "[%key:" not in (PACKAGE / "translations" / "en.json").read_text(encoding="utf-8")


def test_key_trees_and_placeholders_are_equal(tool: ModuleType, files: dict[str, dict[str, Any]],
                                              flat: dict[str, dict[tuple[str, ...], str]]) -> None:
    """en and uk have the same keys and, for each key, the same placeholders; the generator's checks pass."""
    assert flat["en"].keys() == flat["uk"].keys()
    for path, text in flat["en"].items():
        assert tool.placeholders(text) == tool.placeholders(flat["uk"][path]), path
    assert tool.check_trees(files) == []


def test_hassfest_rules(tool: ModuleType, flat: dict[str, dict[tuple[str, ...], str]]) -> None:
    """No URL, no HTML, no leading or trailing space; every key matches hassfest's pattern for its kind."""
    for values in flat.values():
        for path, text in values.items():
            assert not tool.RE_URL.search(text), path
            assert text == text.strip() and not tool.RE_HTML.search(text), path
            if path[0] == "entity":
                assert tool.RE_SLUG.match(path[1]) and tool.RE_TRANSLATION_KEY.match(path[2]), path
            if path[0] == "exceptions":
                assert tool.RE_SLUG.match(path[1]), path
            if path[0] == "selector":
                assert tool.RE_SLUG.match(path[1]) and tool.RE_TRANSLATION_KEY.match(path[3]), path


def test_the_generator_refuses_bad_texts(tool: ModuleType, files: dict[str, dict[str, Any]]) -> None:
    """A URL, a key outside hassfest's patterns, a placeholder in a state and a missing uk key are each reported."""
    trees = json.loads(json.dumps(files))
    trees["en"]["config"]["error"]["unknown"] = "See https://example.com/help"
    trees["en"]["entity"]["sensor"]["Mode-X"] = {"name": "Mode"}
    trees["en"]["entity"]["sensor"]["mode"]["state"]["fault"] = "Fault {code}"
    trees["en"]["exceptions"]["refused-busy"] = {"message": "Busy"}
    del trees["uk"]["config"]["abort"]["unsupported"]
    found = "\n".join(tool.check_trees(trees))
    for expected in ("en: config.error.unknown: holds a URL", "en: entity.sensor.Mode-X.name: the key 'Mode-X'",
                     "en: entity.sensor.mode.state.fault: may not hold placeholders",
                     "en: exceptions.refused-busy.message: the key 'refused-busy'",
                     "uk: config.abort.unsupported: missing (a static key of core.i18n)",
                     "uk: config.abort.unsupported: only in en"):
        assert expected in found, found


def test_a_missing_phrasebook_or_phrase_names_what_to_add(tool: ModuleType, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing or broken family phrasebook is a problem, not a traceback; a missing family phrase names the
    phrasebook entry to add as well as the translation key it fills."""
    phrases = tmp_path / "i18n"
    shutil.copytree(PHRASES, phrases)
    (phrases / "families" / "cvte_3ku_v1.uk.json").unlink()
    (phrases / "families" / "smg_classic_v1.uk.json").write_text("{", encoding="utf-8")
    book = phrases / "families" / "smg_classic_v1.en.json"
    data = json.loads(book.read_text(encoding="utf-8"))
    del data["enums"]["mode"]["standby"]
    book.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(tool, "PHRASES", phrases)
    catalogue = shipped_catalogue()
    specs, problems = tool.entity_specs(catalogue), []
    for lang in ("en", "uk"):
        tool.translation(lang, catalogue, specs, problems)
    assert "uk: tools/i18n/families/cvte_3ku_v1.uk.json is missing" in problems
    assert any(p.startswith("uk: tools/i18n/families/smg_classic_v1.uk.json is not valid JSON") for p in problems)
    assert ("en: entity.sensor.mode.state.standby: no phrase; add tools/i18n/families/smg_classic_v1.en.json: "
            "enums.mode.standby") in problems
    assert any(p.startswith("uk: ") and "; add tools/i18n/families/cvte_3ku_v1.uk.json: " in p for p in problems)
    assert not [p for p in problems if p.startswith("en: ") and "cvte_3ku_v1" in p]


def test_every_static_key_exists(files: dict[str, dict[str, Any]], tool: ModuleType) -> None:
    """Every key core.i18n spells for the flows, issues, selectors and exceptions is in both files."""
    for tree in files.values():
        assert all(tool._has(tree, key) for key in i18n.STATIC_KEYS)


@pytest.mark.parametrize("lang", ["en", "uk"])
def test_each_transport_brings_every_text_it_names(tool: ModuleType, lang: str) -> None:
    """A transport's phrasebook alone holds its form, its menu entries, the flow error of each of its failures and its
    choices' options (DEVELOPING §2.4): no transport leans on another's texts, so one can leave the registry alone."""
    for transport in EXTENSIONS.transports.values():
        book = json.loads((PHRASES / "transports" / f"{transport.kind}.{lang}.json").read_text(encoding="utf-8"))
        assert [key for key in sorted(i18n.extension_keys([transport])) if not tool._has(book, key)] == [], \
            transport.kind


def test_every_profile_key_exists(files: dict[str, dict[str, Any]], tool: ModuleType) -> None:
    """Rule and mode-rule refusals, the warning-bit, counter and setting selectors, for every shipped profile."""
    catalogue = tool.build_catalogue(tool.read_profile_documents(PACKAGE / "profiles"), tool.EXTENSIONS)
    for profile in (*catalogue.families.values(), *catalogue.models.values()):
        keys = [f"exceptions.{i18n.exception_key(Refusal(RefusalReason.RULE, rule.id))}.message"
                for rule in profile.rules]
        keys += [f"exceptions.{i18n.exception_key(Refusal(RefusalReason.MODE, m.id))}.message"
                 for m in profile.mode_rules]
        keys += [f"selector.warning_bit.options.{bit}" for w in profile.status if w.key == "warning"
                 for _, bit in w.bits]
        keys += [f"selector.energy_counter.options.{c.key}" for c in profile.energy.counters]
        keys += [f"selector.setting_name.options.{k}" for k, s in profile.settings.items() if s.write is not None]
        for tree in files.values():
            assert [key for key in keys if not tool._has(tree, key)] == [], profile.id


def test_every_enum_of_the_core_has_its_texts(files: dict[str, dict[str, Any]], tool: ModuleType) -> None:
    """The verdicts, issue variants, flow errors, options variants and the selectors of the walked enums."""
    for tree in files.values():
        for verdict in Verdict:
            assert tool._has(tree, f"entity.event.setting_change.state_attributes.event_type.state.{verdict}")
        assert all(tool._has(tree, f"issues.{i18n.issue_key(IssueKind.LINK_DOWN, c)}") for c in LinkDownCause)
        assert all(tool._has(tree, f"issues.{i18n.issue_key(IssueKind.SETTING_LOCKED, r)}") for r in LockReason)
        options_errors = (FlowError.CONSENT_REQUIRED, FlowError.NO_COUNTERS, FlowError.INVALID_WINDOW)
        assert all(tool._has(tree, f"{'options' if e in options_errors else 'config'}.error.{i18n.flow_error_key(e)}")
                   for e in FlowError)
        assert all(tool._has(tree, f"options.step.{i18n.options_variant(level, s)}")
                   for level in ControlLevel for s in (None, *SupportLevel))
        assert set(tree["selector"]["risk"]["options"]) == {"none", "battery_charging", "output", "protection",
                                                            "shutdown"}


def test_every_build_specs_key_exists(files: dict[str, dict[str, Any]], tool: ModuleType) -> None:
    """Every entity name and state the real build_specs gives, at every level and fact, is in both files."""
    catalogue = tool.build_catalogue(tool.read_profile_documents(PACKAGE / "profiles"), tool.EXTENSIONS)
    for profile in (*catalogue.families.values(), *catalogue.models.values()):
        for support in SupportLevel:
            for level in ControlLevel:
                for facts in (InstallFacts(has_pv=False), InstallFacts(has_pv=True)):
                    for spec in build_specs(profile, support, level, facts):
                        base = f"entity.{spec.platform}.{spec.key}"
                        wanted = [f"{base}.name", *(f"{base}.state.{o}" for o in spec.options or ())]
                        for tree in files.values():
                            assert [k for k in wanted if not tool._has(tree, k)] == [], (profile.id, spec.key)


def test_uk_equals_en_only_for_codes(flat: dict[str, dict[tuple[str, ...], str]]) -> None:
    """A uk text equal to its en text is made only of allow-listed codes, units, numbers and punctuation."""
    same = {path: text for path, text in flat["uk"].items() if flat["en"][path] == text}
    for path, text in same.items():
        words = re.findall(r"[^\W\d_]+\d*|\d+[^\W_]*", re.sub(r"{\w+}", "", text))
        assert all(w in CODES or w.isdigit() for w in words), (path, text)
    assert same, "the codes and units are expected to stay the same"


def test_uk_names_of_default_entities_fit_a_phone_tile(files: dict[str, dict[str, Any]]) -> None:
    """The uk name of every default-enabled entity is at most 24 characters (DEVELOPING §12.3 rule 7)."""
    entity = files["uk"]["entity"]
    for key, canon in CANON.items():
        if canon.enabled_default and key in entity.get(canon.platform, {}):
            name = entity[canon.platform][key]["name"]
            assert len(name) <= 24, (key, name)


def test_english_entity_names_are_frozen(files: dict[str, dict[str, Any]]) -> None:
    """The en names that new entity_ids derive from do not change silently."""
    entity = files["en"]["entity"]
    assert {key: entity[CANON[key].platform][key]["name"] for key in EN_NAMES} == EN_NAMES
    assert entity["select"]["output_source_priority"]["name"] == "Output source priority (set)"
    assert files["uk"]["entity"]["select"]["output_source_priority"]["name"] == "Пріоритет живлення (задати)"


def test_data_descriptions_describe_fields(files: dict[str, dict[str, Any]]) -> None:
    """Every field has a description, and every description belongs to a field of its step or section."""
    for tree in files.values():
        for flow in ("config", "options"):
            for step_id, step in tree[flow]["step"].items():
                for part in (step, *step.get("sections", {}).values()):
                    assert set(part.get("data_description", {})) == set(part.get("data", {})), (flow, step_id)


def test_core_texts_name_no_vendor_connector_or_program() -> None:
    """The vendor-neutral texts name no vendor, connector or LCD program number; only no_modbus_* names PI30."""
    for lang in ("en", "uk"):
        core = json.loads((PHRASES / f"core.{lang}.json").read_text(encoding="utf-8"))
        for path, text in _leaves(core):
            lowered = text.lower()
            allowed = ("pi30",) if path[-1].startswith("no_modbus_") else ()
            assert not [v for v in VENDORS if v in lowered and v not in allowed], (lang, path)
            assert not [c for c in CONNECTORS if c in lowered], (lang, path)
            assert not LCD_PROGRAM.search(text), (lang, path)


def _leaves(tree: dict[str, Any], path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], str]]:
    found = []
    for key, value in tree.items():
        found += _leaves(value, path + (key,)) if isinstance(value, dict) else [(path + (key,), value)]
    return found


@pytest.mark.parametrize(("key", "items"), [
    ("config.error.no_modbus_serial", (0, 1)), ("config.error.no_modbus_tcp", (0, 1)),
    ("config.step.unsupported.description", (0, 1, 2)), ("config.step.confirm_monitor.description", (0, 1, 2)),
    ("config.step.confirm_experimental.description", (0, 1, 2)), ("issues.unsupported_model.description", (2,)),
    ("issues.experimental_model.description", (0, 1, 2)),
])
def test_what_to_send(files: dict[str, dict[str, Any]], key: str, items: tuple[int, ...]) -> None:
    """The «what to send» items appear where DEVELOPING §10.1 lists them: photos, the app name, the diagnostics file."""
    for lang, tree in files.items():
        text = _text(tree, key).lower()
        for item in items:
            assert all(word in text for word in SEND[lang][item]), (lang, key, item)


def test_diagnosis_texts(files: dict[str, dict[str, Any]]) -> None:
    """no_modbus_* name PI30 and the DTR/RTS hint; identity_empty names a missing serial; device_exception a code."""
    for lang, tree in files.items():
        errors = tree["config"]["error"]
        assert all("PI30" in errors[k] and "DTR/RTS" in errors[k] for k in ("no_modbus_serial", "no_modbus_tcp"))
        assert ("serial number" if lang == "en" else "серійний номер") in errors["identity_empty"]
        assert "{code}" in errors["device_exception"] and "4–6" in errors["device_exception"]
        assert "{example_url}" in errors["invalid_address"]


def test_the_texts_the_owner_reads(files: dict[str, dict[str, Any]]) -> None:
    """The control consent says the device page then writes without asking; the export outcome says how to fetch
    the file; the summary line has its values; every confirm variant starts at monitor only."""
    for lang, tree in files.items():
        options, steps = tree["options"], tree["config"]["step"]
        assert ("without asking" if lang == "en" else "без додаткового запитання") in \
            options["step"]["consent_control"]["description"]
        assert "{path}" in options["abort"]["outcome_export_settings_ok"]
        assert "File editor" in options["abort"]["outcome_export_settings_ok"]
        assert {"writes_today", "daily_limit", "locks", "age_s", "profile"} <= set(re.findall(
            r"{(\w+)}", options["step"]["init_owner"]["description"]))
        start = "Monitor only" if lang == "en" else "Лише спостереження"
        assert all(start in steps[f"confirm_{s}"]["description"] for s in ("full", "monitor", "experimental"))
        assert set(re.findall(r"{(\w+)}", tree["issues"]["setting_locked_mismatch"]["fix_flow"]["step"]["confirm"][
            "description"])) == {"requested", "observed", "program"}
        assert tree["device"]["inverter"]["name"] == ("Inverter" if lang == "en" else "Інвертор")
        assert tree["entity"]["binary_sensor"]["grid"]["state"] == (
            {"on": "Present", "off": "Absent"} if lang == "en" else {"on": "Є", "off": "Немає"})


def test_counts_and_terms_the_owner_reads(files: dict[str, dict[str, Any]]) -> None:
    """Write counts are FC16 sends of 24 hours, worded without plurals; the daily battery counters are energies; the
    identity table names the rated power; the Ukrainian texts use the household terms, no calques."""
    words = {"en": ("Writes in 24 h", "The limit of writes in 24 hours ({limit}) is reached",
                    "Battery charge energy today", "Rated power"),
             "uk": ("Записів за 24 год", "Вичерпано ліміт записів за 24 години ({limit})",
                    "Енергія заряду батареї сьогодні", "Номінальна потужність")}
    for lang, (hub, budget, charge_today, rated) in words.items():
        tree = files[lang]
        assert hub in tree["options"]["step"]["init_owner"]["description"]
        assert tree["issues"]["write_budget_exhausted"]["description"].startswith(budget)
        assert "{limit}) " in tree["exceptions"]["refused_rate_daily"]["message"]
        assert tree["entity"]["sensor"]["battery_charge_energy_today"]["name"] == charge_today
        assert rated in tree["config"]["step"]["confirm_full"]["description"]
    every_uk = json.dumps(files["uk"], ensure_ascii=False)
    assert not [calque for calque in ("Цю модель ще не підтримано", "говорить текстовим", "проти прозорого",
                                      "перекладає") if calque in every_uk]


def test_a_server_rendered_list_starts_its_own_paragraph(flat: dict[str, dict[tuple[str, ...], str]]) -> None:
    """Markdown makes a list of a `{changes}` or `{status}` block only when a blank line comes before it."""
    for lang, leaves in flat.items():
        for path, text in leaves.items():
            for name in ("changes", "status"):
                before = text.partition(f"{{{name}}}")[0]
                assert f"{{{name}}}" not in text or before == "" or before.endswith("\n\n"), (lang, path)


def test_the_reconfigure_menu_explains_its_choices_as_the_first_one(files: dict[str, dict[str, Any]]) -> None:
    for tree in files.values():
        steps = tree["config"]["step"]
        assert steps["reconfigure"]["menu_option_descriptions"] == steps["user"]["menu_option_descriptions"]


def test_event_attributes_show_labels_for_their_values(files: dict[str, dict[str, Any]]) -> None:
    """The setting a change wrote, the reason of its verdict and the bit of a fault or warning event read as words:
    every value the core can put there has a label in both languages."""
    catalogue = shipped_catalogue()
    profiles = (*catalogue.families.values(), *catalogue.models.values())
    settings = {key for p in profiles for key, spec in p.settings.items() if spec.write}
    reasons = {f"refused_{r}" for r in RefusalReason if r not in (RefusalReason.RULE, RefusalReason.MODE)} | {
        f"write_{v}" for v in (Verdict.MISMATCH, Verdict.UNCONFIRMED, Verdict.CANCELLED)} | {
        f"write_rejected_{m}" for m in RejectMeaning if m != RejectMeaning.UNCERTAIN} | {
        f"refused_rule_{rule.id}" for p in profiles for rule in p.rules} | {
        f"refused_mode_{mode.id}" for p in profiles for mode in p.mode_rules}
    for lang, tree in files.items():
        change = tree["entity"]["event"]["setting_change"]["state_attributes"]
        assert set(change["setting"]["state"]) == settings, lang
        assert set(change["reason"]["state"]) == reasons, lang
        for word in ("fault", "warning"):
            bits = {bit for p in profiles for w in p.status if w.key == word for _, bit in w.bits}
            assert set(tree["entity"]["event"][f"{word}_event"]["state_attributes"]["code"]["state"]) == bits | {
                "other"}, (lang, word)


def test_icons_are_valid(tool: ModuleType) -> None:
    """icons.json names mdi icons for entity keys of the specs; a state icon differs from its default."""
    icons = json.loads((PACKAGE / "icons.json").read_text(encoding="utf-8"))
    assert set(icons) == {"entity"}
    for platform, entries in icons["entity"].items():
        assert tool.RE_SLUG.match(platform)
        for key, entry in entries.items():
            assert tool.RE_TRANSLATION_KEY.match(key) and entry["default"].startswith("mdi:")
            assert all(icon.startswith("mdi:") and icon != entry["default"] for icon in entry.get("state", {}).values())
    assert icons["entity"]["binary_sensor"]["grid"] == {"default": "mdi:transmission-tower",
                                                         "state": {"off": "mdi:transmission-tower-off"}}
