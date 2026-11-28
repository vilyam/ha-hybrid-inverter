"""INV17: nothing outside the coordinator's own refresh re-arms the poll timer.

Every coordinator call that refreshes or publishes through the timer re-arms it (HA:helpers/update_coordinator.py
L600-601), so the package names none of them; out-of-poll publishes update the data and the listeners only. The
first refresh belongs to setup, in the package's __init__.py.
"""
from __future__ import annotations

from . import PACKAGE, code_uses, package_files, rel

RE_ARMING = frozenset({"async_set_updated_data", "async_request_refresh", "async_refresh", "_async_refresh",
                       "_schedule_refresh"})
FIRST_REFRESH = frozenset({"async_config_entry_first_refresh"})
SETUP = PACKAGE / "__init__.py"


def test_no_timer_re_arming_call() -> None:
    """No code of the package names a coordinator call that re-arms the poll timer."""
    problems = [f"{rel(path)}:{line}: {name}" for path in package_files() for line, name in code_uses(path, RE_ARMING)]
    assert not problems, "\n".join(problems)


def test_first_refresh_only_in_setup() -> None:
    """async_config_entry_first_refresh is called only by the setup in __init__.py."""
    problems = [f"{rel(path)}:{line}: {name}" for path in package_files() if path != SETUP
                for line, name in code_uses(path, FIRST_REFRESH)]
    assert not problems, "\n".join(problems)
