"""The CHANGELOG cannot lag the manifest: its newest entry is the version the manifest ships, with its tag link.

The release workflow refuses a tag that differs from the manifest's version, and the release notes are the
CHANGELOG, so the two must name the same version.
"""
from __future__ import annotations

import json
import re
from datetime import date

from . import PACKAGE, ROOT

_VERSION_HEADING = re.compile(r"^## \[(?P<version>[0-9]+\.[0-9]+\.[0-9]+)\](?P<rest>.*)$", re.MULTILINE)


def test_the_newest_entry_is_the_manifest_version_with_its_tag_link() -> None:
    """The first `## [x.y.z] - YYYY-MM-DD` heading names the manifest's version and a real date, and a link
    reference `[x.y.z]: …/releases/tag/x.y.z` follows."""
    version = json.loads((PACKAGE / "manifest.json").read_text(encoding="utf-8"))["version"]
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    newest = _VERSION_HEADING.search(text)
    assert newest, "CHANGELOG.md has no '## [x.y.z] - YYYY-MM-DD' heading"
    assert newest["version"] == version, f"the newest entry is {newest['version']}, the manifest ships {version}"
    dated = re.fullmatch(r" - ([0-9]{4}-[0-9]{2}-[0-9]{2})", newest["rest"])
    assert dated, f"the heading of {version} is not followed by ' - YYYY-MM-DD': {newest['rest']!r}"
    date.fromisoformat(dated[1])
    reference = re.compile(rf"^\[{re.escape(version)}\]: https://github\.com/[^/\s]+/[^/\s]+/releases/tag/(\S+)$",
                           re.MULTILINE).search(text)
    assert reference, f"CHANGELOG.md has no link reference [{version}]: https://github.com/…/releases/tag/…"
    assert reference[1] == version, f"the link reference of {version} points at the tag {reference[1]}"
