## What and why

<!-- One change per pull request. Say what it does and why. -->

## Checks

- [ ] The tests pass: `python -m pytest -p no:cacheprovider -q -rs`
- [ ] Every generator's `--check` passes: `gen_translations.py`, `gen_fsm_docs.py`, `gen_support_matrix.py`,
      `gen_brand_icons.py`, `set_repo.py`; and `validate_profiles.py`, `fsm_check.py`
- [ ] New user-visible text is in the phrasebooks of both languages (English and Ukrainian)
- [ ] This changes a contract module: it says so here, and every consumer changes in this pull request
      (no contract change: delete this line)
- [ ] No real serial number, host, address or key in any file

The rules for a pull request are in
[DEVELOPING §16](https://github.com/vilyam/ha-hybrid-inverter/blob/main/docs/DEVELOPING.md#16-contributing-and-contract-changes).
