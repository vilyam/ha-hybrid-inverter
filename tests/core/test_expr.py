"""The profile expression parser: the grammar, hostile inputs, slug resolution and the V8 type rules."""
from __future__ import annotations

import pytest

from custom_components.hybrid_inverter.core.expr import (All, AnyOf, Cmp, ExprError, Key, KeyInfo, Lit, Sum, evaluate,
                                                         parse)

VOLTS = KeyInfo(0.1, "V", None)
KEYS = {
    "bulk": VOLTS, "float_v": VOLTS, "back": VOLTS,
    "soc_low": KeyInfo(1.0, "%", None), "soc_high": KeyInfo(1.0, "%", None),
    "amps": KeyInfo(0.1, "A", None),
    "mode": KeyInfo(1.0, None, {"standby": 1, "fault": 6}),
    "battery_type": KeyInfo(1.0, None, {"agm": 0, "lib": 8}),
}

GRAMMAR = [
    ("bulk <= 290", Cmp(Key("bulk"), "<=", Lit(290))),
    ("float_v <= bulk", Cmp(Key("float_v"), "<=", Key("bulk"))),
    ("soc_low < soc_high", Cmp(Key("soc_low"), "<", Key("soc_high"))),
    ("float_v < back <= bulk", All((Cmp(Key("float_v"), "<", Key("back")), Cmp(Key("back"), "<=", Key("bulk"))))),
    ("back <= bulk - 4", Cmp(Key("back"), "<=", Sum(Key("bulk"), "-", Lit(4)))),
    ("back >= float_v + 10", Cmp(Key("back"), ">=", Sum(Key("float_v"), "+", Lit(10)))),
    ("back-4 < bulk", Cmp(Sum(Key("back"), "-", Lit(4)), "<", Key("bulk"))),
    ("bulk > -5", Cmp(Key("bulk"), ">", Lit(-5))),
    ("bulk - -5 > 0", Cmp(Sum(Key("bulk"), "-", Lit(-5)), ">", Lit(0))),
    ("mode != 'fault'", Cmp(Key("mode"), "!=", Lit(6))),
    ("'standby' == mode", Cmp(Lit(1), "==", Key("mode"))),
    ("mode <= 10", Cmp(Key("mode"), "<=", Lit(10))),
    ("battery_type != 'lib' or bulk <= 290",
     AnyOf((Cmp(Key("battery_type"), "!=", Lit(8)), Cmp(Key("bulk"), "<=", Lit(290))))),
    ("back == 0 or float_v < back <= bulk - 4",
     AnyOf((Cmp(Key("back"), "==", Lit(0)),
            All((Cmp(Key("float_v"), "<", Key("back")), Cmp(Key("back"), "<=", Sum(Key("bulk"), "-", Lit(4)))))))),
    ("bulk > 0 and amps > 0 and soc_low > 0",
     All((Cmp(Key("bulk"), ">", Lit(0)), Cmp(Key("amps"), ">", Lit(0)), Cmp(Key("soc_low"), ">", Lit(0))))),
    ("(bulk > 0 or amps > 0) and soc_low >= 5",
     All((AnyOf((Cmp(Key("bulk"), ">", Lit(0)), Cmp(Key("amps"), ">", Lit(0)))), Cmp(Key("soc_low"), ">=", Lit(5))))),
    ("soc_low < 5 or soc_low > 50 or mode == 'fault'",
     AnyOf((Cmp(Key("soc_low"), "<", Lit(5)), Cmp(Key("soc_low"), ">", Lit(50)), Cmp(Key("mode"), "==", Lit(6))))),
]


@pytest.mark.parametrize(("src", "expected"), GRAMMAR, ids=[src for src, _ in GRAMMAR])
def test_grammar(src: str, expected: object) -> None:
    """Each form of the grammar gives its AST: chains are conjunctions, offsets literals, slugs raws."""
    assert parse(src, keys=KEYS) == expected


HOSTILE = [
    "r333 > 1",                       # a register number, not a key
    "bulk > 1.5",                     # a float
    "abs(bulk) > 1",                  # a call
    "bulk.real > 1",                  # an attribute
    "__import__ > 1",                 # a dunder name
    "bulk / 2 > 1",                   # division
    "bulk * 2 > 1",                   # multiplication
    "bulk + amps > 1",                # an offset that is not a literal
    "bulk ** 2 > 1",
    "bulk[0] > 1",
    "\"lib\" == battery_type",       # double quotes
    "not bulk > 1",
    "bulk > 1 if 1 else 2",
    "lambda: bulk",
    "True",
    "bulk",                           # no comparison
    "",
    "bulk <",
    "(bulk > 1",
    "bulk > 1)",
    "bulk > 1 and",
    "unknown_key > 1",
    "Bulk > 1",
    "1 < 2",                          # no key
]


@pytest.mark.parametrize("src", HOSTILE)
def test_hostile_inputs_are_rejected(src: str) -> None:
    """Anything outside the grammar is an ExprError, never evaluated."""
    with pytest.raises(ExprError):
        parse(src, keys=KEYS)


@pytest.mark.parametrize(("src", "reason"), [
    ("bulk < soc_low", "same scale and unit"),            # mixed scales and units
    ("bulk < amps", "same scale and unit"),               # same scale, other unit
    ("mode < bulk", "enum key compares only with a literal"),
    ("mode == battery_type", "enum key compares only with a literal"),
    ("bulk == 'fault'", "slug compares only with an enum key"),
    ("mode == 'lib'", "is not a value of mode"),
    ("mode + 1 > 2", "offsets apply to numeric keys only"),
    ("'fault' + 1 == mode", "offsets apply to numeric keys only"),
    ("mode == 'Fault'", "invalid slug"),
])
def test_type_rules(src: str, reason: str) -> None:
    """V8: compared keys share scale and unit, enum keys meet literals only, slugs belong to the compared enum."""
    with pytest.raises(ExprError, match=reason):
        parse(src, keys=KEYS)


def test_the_error_names_the_expression() -> None:
    """The message starts with the source text, so a profile problem points at its expression."""
    with pytest.raises(ExprError, match=r"^'bulk / 2 > 1': "):
        parse("bulk / 2 > 1", keys=KEYS)


def test_identity_expressions_see_identity_fields_only() -> None:
    """The catalogue parses `accept` and `fallbacks[].when` with the identity fields as the only keys."""
    fields = {name: KeyInfo(1.0, None, None) for name in ("model_code", "variant", "rated_power_w")}
    assert parse("variant >= 3 and variant <= 6", keys=fields) == All(
        (Cmp(Key("variant"), ">=", Lit(3)), Cmp(Key("variant"), "<=", Lit(6))))
    with pytest.raises(ExprError, match="unknown key 'bulk'"):
        parse("variant == 1 or bulk > 0", keys=fields)


def test_parsed_rules_evaluate_on_raws() -> None:
    """A parsed rule evaluates exactly on raw integers, and None when a key is unknown."""
    rule = parse("back == 0 or float_v < back <= bulk - 4", keys=KEYS)
    assert evaluate(rule, {"back": 0, "float_v": 270, "bulk": 284}) is True
    assert evaluate(rule, {"back": 275, "float_v": 270, "bulk": 284}) is True
    assert evaluate(rule, {"back": 282, "float_v": 270, "bulk": 284}) is False
    assert evaluate(rule, {"back": 275, "float_v": 270}) is None
