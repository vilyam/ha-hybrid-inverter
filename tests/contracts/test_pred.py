"""The predicate AST: integer evaluation with unknown keys, and the bounds that rules put on one key."""
from __future__ import annotations

import operator

import pytest

from custom_components.hybrid_inverter.core.expr import All, AnyOf, Cmp, Key, Lit, Sum, derive_bounds, evaluate, keys

A, B, C, T = Key("a"), Key("b"), Key("c"), Key("t")
OPS = {"<": operator.lt, "<=": operator.le, "==": operator.eq, "!=": operator.ne, ">=": operator.ge, ">": operator.gt}
TRUE, FALSE = Cmp(Lit(1), "==", Lit(1)), Cmp(Lit(1), "==", Lit(2))


@pytest.mark.parametrize("op", list(OPS))
@pytest.mark.parametrize("left, right", [(1, 2), (2, 2), (3, 2)])
def test_comparisons(op: str, left: int, right: int) -> None:
    assert evaluate(Cmp(A, op, B), {"a": left, "b": right}) is OPS[op](left, right)


@pytest.mark.parametrize("a, b, c, expected", [(1, 2, 2, True), (1, 2, 1, False), (2, 2, 3, False), (0, 5, 9, True)])
def test_chains_are_conjunctions(a: int, b: int, c: int, expected: bool) -> None:
    chain = All((Cmp(A, "<", B), Cmp(B, "<=", C)))           # a < b <= c
    assert evaluate(chain, {"a": a, "b": b, "c": c}) is expected


@pytest.mark.parametrize("parts, all_, any_", [
    ((), True, False), ((TRUE,), True, True), ((FALSE,), False, False),
    ((TRUE, TRUE), True, True), ((TRUE, FALSE), False, True), ((FALSE, FALSE), False, False)])
def test_and_or_truth_tables(parts: tuple, all_: bool, any_: bool) -> None:
    assert evaluate(All(parts), {}) is all_
    assert evaluate(AnyOf(parts), {}) is any_


def test_nested_and_or() -> None:
    expr = AnyOf((Cmp(A, "==", Lit(0)), All((Cmp(B, "<", A), Cmp(A, "<=", C)))))   # a == 0 or b < a <= c
    assert evaluate(expr, {"a": 0, "b": 9, "c": 0}) is True
    assert evaluate(expr, {"a": 5, "b": 1, "c": 5}) is True
    assert evaluate(expr, {"a": 5, "b": 6, "c": 9}) is False


def test_sums_with_offsets() -> None:
    assert evaluate(Cmp(B, ">=", Sum(A, "+", Lit(10))), {"a": 200, "b": 210}) is True
    assert evaluate(Cmp(B, ">=", Sum(A, "+", Lit(10))), {"a": 201, "b": 210}) is False
    assert evaluate(Cmp(A, "<=", Sum(Sum(B, "-", Lit(4)), "+", Lit(1))), {"a": 287, "b": 290}) is True


@pytest.mark.parametrize("expr", [
    Cmp(A, "<", B),
    All((TRUE, Cmp(A, "<", B))),
    All((FALSE, Cmp(A, "<", B))),            # unknown wins even where the other part already decides
    AnyOf((TRUE, Cmp(A, "<", B))),
    Cmp(Sum(B, "+", Lit(1)), "==", Lit(2)),
])
@pytest.mark.parametrize("values", [{"a": 1}, {"a": 1, "b": None}])
def test_an_unknown_key_gives_none(expr, values: dict) -> None:
    assert evaluate(expr, values) is None


def test_keys() -> None:
    expr = AnyOf((Cmp(A, "==", Lit(0)), All((Cmp(Sum(B, "-", Lit(4)), "<", A), Cmp(A, "<=", C)))))
    assert keys(expr) == frozenset({"a", "b", "c"})
    assert keys(TRUE) == frozenset()


# ---------------------------------------------------------------- derive_bounds

@pytest.mark.parametrize("op, expected", [("<", (None, 49)), ("<=", (None, 50)), ("==", (50, 50)),
                                          (">=", (50, None)), (">", (51, None)), ("!=", (None, None))])
def test_bounds_per_operator(op: str, expected: tuple) -> None:
    assert derive_bounds("t", [Cmp(T, op, B)], {"b": 50}) == expected


@pytest.mark.parametrize("op, expected", [("<", (51, None)), ("<=", (50, None)), ("==", (50, 50)),
                                          (">=", (None, 50)), (">", (None, 49))])
def test_bounds_with_the_target_on_the_right(op: str, expected: tuple) -> None:
    assert derive_bounds("t", [Cmp(B, op, T)], {"b": 50}) == expected


def test_bounds_with_offsets() -> None:
    assert derive_bounds("t", [Cmp(T, "<=", Sum(B, "-", Lit(4)))], {"b": 290}) == (None, 286)
    assert derive_bounds("t", [Cmp(B, ">=", Sum(T, "+", Lit(10)))], {"b": 210}) == (None, 200)   # target with offset
    assert derive_bounds("t", [Cmp(Sum(T, "-", Lit(4)), ">", B)], {"b": 100}) == (105, None)


def test_bounds_from_a_chain() -> None:
    chain = All((Cmp(A, "<", T), Cmp(T, "<", B)))             # a < t < b
    assert derive_bounds("t", [chain], {"a": 10, "b": 20}) == (11, 19)


def test_the_tightest_bounds_win() -> None:
    rules = [Cmp(T, "<=", A), Cmp(T, "<=", B), Cmp(T, ">=", Lit(5)), Cmp(T, ">", Lit(7))]
    assert derive_bounds("t", rules, {"a": 30, "b": 25}) == (8, 25)


def test_any_of_gives_no_bound() -> None:
    either = AnyOf((Cmp(T, "==", Lit(0)), All((Cmp(A, "<", T), Cmp(T, "<=", B)))))
    assert derive_bounds("t", [either], {"a": 10, "b": 20}) == (None, None)
    assert derive_bounds("t", [All((Cmp(T, "<=", Lit(50)), either))], {"a": 10, "b": 20}) == (None, 50)


def test_self_reference_is_ignored() -> None:
    assert derive_bounds("t", [Cmp(T, "<", Sum(T, "+", Lit(1)))], {"t": 3}) == (None, None)


def test_a_side_that_does_not_evaluate_gives_no_bound() -> None:
    assert derive_bounds("t", [Cmp(T, "<=", B), Cmp(T, ">=", A)], {"a": 3}) == (3, None)


def test_rules_without_the_target_give_no_bound() -> None:
    assert derive_bounds("t", [Cmp(A, "<", B)], {"a": 1, "b": 2}) == (None, None)
    assert derive_bounds("t", [], {}) == (None, None)
