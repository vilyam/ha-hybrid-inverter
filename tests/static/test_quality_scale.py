"""quality_scale.yaml decides every rule of Home Assistant's quality scale, once, with a reason for each exemption.

hassfest does not validate the file of a custom integration, so this test does: the rules are those of
`script/hassfest/quality_scale.py` at Home Assistant 2026.11.2 (`ALL_RULES`, L36-95), the release the glue is
checked against.
"""
from __future__ import annotations

import re

from . import PACKAGE

RULES = (
    "action-setup", "appropriate-polling", "brands", "common-modules", "config-flow", "config-flow-test-coverage",
    "dependency-transparency", "docs-actions", "docs-conditions", "docs-high-level-description",
    "docs-installation-instructions", "docs-removal-instructions", "docs-triggers", "entity-event-setup",
    "entity-unique-id", "has-entity-name", "runtime-data", "test-before-configure", "test-before-setup",
    "unique-config-entry",
    "action-exceptions", "config-entry-unloading", "docs-configuration-parameters", "docs-installation-parameters",
    "entity-unavailable", "integration-owner", "log-when-unavailable", "parallel-updates", "reauthentication-flow",
    "test-coverage",
    "devices", "diagnostics", "discovery", "discovery-update-info", "docs-data-update", "docs-examples",
    "docs-known-limitations", "docs-supported-devices", "docs-supported-functions", "docs-troubleshooting",
    "docs-use-cases", "dynamic-devices", "entity-category", "entity-device-class", "entity-disabled-by-default",
    "entity-translations", "exception-translations", "icon-translations", "reconfiguration-flow", "repair-issues",
    "stale-devices",
    "async-dependency", "inject-websession", "strict-typing",
)
_RULE = re.compile(r"^  ([a-z0-9-]+):(?: (done|todo))?$")
_STATUS = re.compile(r"^    status: (done|todo|exempt)$")


def test_every_rule_is_decided_once() -> None:
    lines = (PACKAGE / "quality_scale.yaml").read_text(encoding="utf-8").splitlines()
    found = [match.group(1) for line in lines if (match := _RULE.match(line))]
    assert sorted(found) == sorted(RULES) and len(found) == len(set(found))


def test_every_exemption_says_why() -> None:
    lines = (PACKAGE / "quality_scale.yaml").read_text(encoding="utf-8").splitlines()
    for n, line in enumerate(lines):
        status = _STATUS.match(line)
        if status is not None and status.group(1) == "exempt":
            assert lines[n + 1].startswith("    comment: ") and len(lines[n + 1]) > 20, lines[n - 1]
