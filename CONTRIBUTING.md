# Contributing to Hybrid Inverter (Local)

Thank you for helping. This is a beta: right now a report from a real inverter is worth more than code.

Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Without writing code

- **Your inverter is read-only, experimental or not supported yet.** Open a
  [new inverter issue](../../issues/new?template=new_inverter.yml) with the diagnostics file, a photo of the
  communication ports and the rating label (cover the serial number: the diagnostics file masks it, a photo does
  not) and the name of the app you use. The README section [Feedback wanted](README.md#feedback-wanted) lists what
  helps most for each family.
- **You changed a setting and checked it on the inverter display.** Tell us in a
  [setting check](../../issues/new?template=setting_check.yml). A setting becomes «verified» on a model only from
  such a check, and only verified main settings reach the Owner level. Report only changes you would make anyway,
  one setting at a time.
- **Something does not work as the README says.** Open a [bug report](../../issues/new?template=bug_report.yml)
  with the diagnostics file.
- **A text is unclear**, in English or in Ukrainian: a bug report that quotes it and says where it appears is
  enough; it needs no diagnostics file.
- **A write that gets past the consent, the checks or the limits, or a diagnostics file that shows private data:**
  report it privately, as [SECURITY.md](SECURITY.md) says, not in an issue.

## Code, profiles and texts

[docs/DEVELOPING.md](docs/DEVELOPING.md) is the architecture and the reference. Read §0 first; then the section of
your change: §4.11 to add a model or a family, §12 for texts, §15 for tests and tools, §16 for the rules a pull
request follows.

### Set up

Python 3.13 or newer; Home Assistant itself is not needed.

```bash
python -m venv .venv && .venv/bin/pip install -r tests/requirements-core.txt
.venv/bin/python -m pytest -p no:cacheprovider -q -rs
```

Five skips are expected: one test of `tests/static/test_ha_api.py` needs a Home Assistant source tree (DEVELOPING
§15.2 shows how to fetch one and set `HA_SRC_ROOT`), and the four tests of the private-string scan need the
maintainers' private list (two of them also run with its key, in their CI). Where a pty cannot be locked (not Linux,
or a container that refuses it), the two pty tests of `tests/wire/test_serial_stream.py` skip too, and where socket
pairs cannot keep message bounds (some systems other than Linux), so do the tests of `tests/shell/test_usb_hid.py`.
`tests/ha` runs on real Home Assistant in CI.

### Rules the checks enforce

- **Generated files are never edited by hand:** `translations/*.json`, `icons.json`, `brand/*.png`,
  `docs/fsm/*.md`, `docs/support-matrix.md`, the support tables between the `support-matrix` markers of both
  READMEs, and `tests/golden/*.json`. Change their source (the phrasebooks in `tools/i18n/`, a profile, a state
  table) and run the generator (DEVELOPING §4.11, §15.3); CI fails a generated file that is not up to date.
- **Every user-visible text is in both languages,** English and Ukrainian, in `tools/i18n/`. If you do not write
  Ukrainian, say so in the pull request and a maintainer adds it; the suite fails until both are there.
- **English entity names are frozen:** they make the entity ids.
- **No real serial number in any file:** register fixtures come from `tools/scrub.py`, and a text fixture is given a
  synthetic serial by hand (DEVELOPING §4.11).
- **Published profile ids are never renamed,** and `verified` names a source that wrote the register on that model
  and checked the display.
- **One change per pull request, with its tests;** both workflows, «Validate» and «Tests», must be green.

## Licence

The project is licensed under the Apache License 2.0. A contribution you submit for inclusion is licensed under the
same terms (section 5 of the [LICENSE](LICENSE)); no other agreement is needed.
