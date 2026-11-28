"""INV13: no request of ours is wrapped in a timeout; the port itself never sleeps and never times out.

A timeout (`asyncio.timeout`, `timeout_at`, `wait_for`) may wait for a task (the quiesce grace), but it must not
wrap anything that sends requests: no timeout block or `wait_for` argument calls a request, and no function that
builds a timeout calls a request itself, however the timeout is bound (an `async with`, a variable, an argument).
"""
from __future__ import annotations

import ast
from collections.abc import Iterator

import pytest

from . import PACKAGE, call_name, package_files, parse, rel

TIMEOUTS = frozenset({"timeout", "timeout_at", "wait_for", "async_timeout"})
REQUESTS = frozenset({"transact", "run_sequence", "async_probe", "async_poll_cycle", "async_write", "async_action",
                      "async_raw_dump", "async_run_action", "async_write_entity", "read_holding_registers",
                      "write_registers"})
PORT_FILE = PACKAGE / "shell" / "port.py"
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _calls(nodes: list[ast.AST]) -> set[str]:
    return {name for root in nodes for node in ast.walk(root)
            if isinstance(node, ast.Call) and (name := call_name(node)) is not None}


def _own_calls(scope: ast.AST) -> set[str]:
    """The names called in a function's (or the module's) own body; nested functions are their own scopes."""
    found, todo = set(), list(ast.iter_child_nodes(scope))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Call) and (name := call_name(node)) is not None:
            found.add(name)
        if not isinstance(node, FUNCTIONS):
            todo.extend(ast.iter_child_nodes(node))
    return found


def _scopes(tree: ast.Module) -> Iterator[ast.AST]:
    yield tree
    yield from (node for node in ast.walk(tree) if isinstance(node, FUNCTIONS))


def problems(tree: ast.Module) -> list[tuple[int, str]]:
    """(line, why) for every timeout that wraps a request, directly or within one function."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncWith, ast.With)) and any(
                isinstance(item.context_expr, ast.Call) and call_name(item.context_expr) in TIMEOUTS
                for item in node.items):
            found += [(node.lineno, f"{name} inside a timeout") for name in sorted(_calls(list(node.body)) & REQUESTS)]
        elif isinstance(node, ast.Call) and call_name(node) == "wait_for" and node.args:
            found += [(node.lineno, f"{name} inside wait_for") for name in sorted(_calls([node.args[0]]) & REQUESTS)]
    for scope in _scopes(tree):
        calls = _own_calls(scope)
        if calls & TIMEOUTS and calls & REQUESTS:
            where = getattr(scope, "name", "the module")
            found.append((getattr(scope, "lineno", 1), f"{where} builds a timeout and calls "
                                                       f"{', '.join(sorted(calls & REQUESTS))}"))
    return sorted(set(found))


def test_no_timeout_around_requests() -> None:
    """No timeout wraps a request-sending call."""
    found = [f"{rel(path)}:{line}: {why}" for path in package_files() for line, why in problems(parse(path))]
    assert not found, "\n".join(found)


@pytest.mark.parametrize("source", [
    "async def f(port, r):\n    async with asyncio.timeout(1):\n        await port.transact(r)",
    "async def f(port, r):\n    await asyncio.wait_for(port.transact(r), 1)",
    "async def f(port, r):\n    deadline = asyncio.timeout(1)\n    async with deadline:\n"
    "        await port.transact(r)",
    "async def f(port, r):\n    call = port.transact(r)\n    await asyncio.wait_for(call, 1)",
], ids=["async-with", "wait-for", "bound-timeout", "bound-call"])
def test_the_rule_catches_each_form(source: str) -> None:
    """Each way of putting a timeout around a request is reported (a self-test of the rule above)."""
    assert problems(ast.parse(source))


def test_the_rule_allows_waiting_for_a_task() -> None:
    """Waiting out a grace for a task, in a function that sends nothing itself, passes."""
    assert not problems(ast.parse("async def quiesce(task, grace):\n    async with asyncio.timeout(grace):\n"
                                  "        await task\n\nasync def poll(port, r):\n    return await port.transact(r)"))


def test_port_never_waits() -> None:
    """shell/port.py names no sleep and no timeout."""
    used = {node.attr if isinstance(node, ast.Attribute) else node.id
            for node in ast.walk(parse(PORT_FILE)) if isinstance(node, (ast.Attribute, ast.Name))}
    assert not used & (TIMEOUTS | {"sleep"}), sorted(used & (TIMEOUTS | {"sleep"}))
