"""The profile expression language (DEVELOPING §4.4): its AST, its parser with the type rules of V8, and its pure
semantics over raw integers (evaluation, and the bounds the comparisons of a conjunction put on a key).

Grammar (recursive descent, no eval):

    expr := disj            disj := conj ("or" conj)*          conj := cmp ("and" cmp)*
    cmp  := "(" expr ")" | sum (CMP sum)+                       a chain a < b <= c is (a < b) and (b <= c)
    sum  := term (("+" | "-") INT)*                             offsets are integer literals only
    term := KEY | INT | SLUG                                    INT := -?[0-9]+   SLUG := '[a-z0-9_]+'

Values are raw integers. Compared keys share their scale and unit; an enum key compares only with a literal, and a
slug is resolved to the raw of the compared key's enum; offsets apply to numeric keys only; every comparison names
a key. Register numbers (`r301`), floats, calls, attributes and division are not part of the language.
"""
from __future__ import annotations

import operator
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Literal

# ---------------------------------------------------------------- the AST and its semantics


@dataclass(frozen=True, slots=True)
class Key:
    """A setting, channel or identity field, by key."""

    name: str


@dataclass(frozen=True, slots=True)
class Lit:
    """A raw integer; slugs are resolved to raws by the parser."""

    value: int


@dataclass(frozen=True, slots=True)
class Sum:
    """`left + right` or `left - right`."""

    left: Term
    op: Literal["+", "-"]
    right: Term


type Term = Key | Lit | Sum


@dataclass(frozen=True, slots=True)
class Cmp:
    """A binary comparison; the parser turns a chain `a < b <= c` into All(a < b, b <= c)."""

    left: Term
    op: Literal["<", "<=", "==", "!=", ">=", ">"]
    right: Term


@dataclass(frozen=True, slots=True)
class All:
    """Every part holds (an empty All holds)."""

    parts: tuple[Pred, ...]


@dataclass(frozen=True, slots=True)
class AnyOf:
    """At least one part holds (an empty AnyOf does not)."""

    parts: tuple[Pred, ...]


type Pred = Cmp | All | AnyOf

_COMPARE: Mapping[str, Callable[[int, int], bool]] = {
    "<": operator.lt, "<=": operator.le, "==": operator.eq, "!=": operator.ne, ">=": operator.ge, ">": operator.gt}
_FLIP = {"<": ">", "<=": ">=", "==": "==", "!=": "!=", ">=": "<=", ">": "<"}


def _term_keys(term: Term) -> Iterator[str]:
    if isinstance(term, Key):
        yield term.name
    elif isinstance(term, Sum):
        yield from _term_keys(term.left)
        yield from _term_keys(term.right)


def _pred_keys(pred: Pred) -> Iterator[str]:
    if isinstance(pred, Cmp):
        yield from _term_keys(pred.left)
        yield from _term_keys(pred.right)
    else:
        for part in pred.parts:
            yield from _pred_keys(part)


def keys(pred: Pred) -> frozenset[str]:
    """Every key the predicate references."""
    return frozenset(_pred_keys(pred))


def _value(term: Term, values: Mapping[str, int]) -> int:
    if isinstance(term, Key):
        return values[term.name]
    if isinstance(term, Lit):
        return term.value
    left, right = _value(term.left, values), _value(term.right, values)
    return left + right if term.op == "+" else left - right


def _holds(pred: Pred, values: Mapping[str, int]) -> bool:
    if isinstance(pred, Cmp):
        return _COMPARE[pred.op](_value(pred.left, values), _value(pred.right, values))
    if isinstance(pred, All):
        return all(_holds(part, values) for part in pred.parts)
    return any(_holds(part, values) for part in pred.parts)


def evaluate(pred: Pred, values: Mapping[str, int]) -> bool | None:
    """Evaluate on raw integers; None when any referenced key is unknown (missing or None): never a guess."""
    if any(values.get(name) is None for name in keys(pred)):
        return None
    return _holds(pred, values)


def _linear(term: Term, target: str, values: Mapping[str, int]) -> tuple[int, int] | None:
    # term == coefficient * target + constant, or None when a key other than the target is unknown
    if isinstance(term, Key):
        if term.name == target:
            return 1, 0
        value = values.get(term.name)
        return None if value is None else (0, value)
    if isinstance(term, Lit):
        return 0, term.value
    left, right = _linear(term.left, target, values), _linear(term.right, target, values)
    if left is None or right is None:
        return None
    sign = 1 if term.op == "+" else -1
    return left[0] + sign * right[0], left[1] + sign * right[1]


def _comparisons(pred: Pred) -> Iterator[Cmp]:
    # every conjunct comparison; a disjunction bounds nothing
    if isinstance(pred, Cmp):
        yield pred
    elif isinstance(pred, All):
        for part in pred.parts:
            yield from _comparisons(part)


def derive_bounds(target: str, preds: Iterable[Pred], values: Mapping[str, int]) -> tuple[int | None, int | None]:
    """The (min, max) raw bounds that the comparisons of `preds` put on `target`, given the other keys' values."""
    low: int | None = None
    high: int | None = None
    for cmp in (c for pred in preds for c in _comparisons(pred)):
        left, right = _linear(cmp.left, target, values), _linear(cmp.right, target, values)
        if left is None or right is None:
            continue                                  # the other side does not evaluate
        coefficient, bound = left[0] - right[0], right[1] - left[1]   # coefficient * target <op> bound
        op = cmp.op
        if coefficient == -1:
            op, bound = _FLIP[op], -bound
        elif coefficient != 1:
            continue                                  # no target, or one on both sides: it bounds nothing
        if op in ("<", "<=", "=="):
            limit = bound - 1 if op == "<" else bound
            high = limit if high is None else min(high, limit)
        if op in (">", ">=", "=="):
            limit = bound + 1 if op == ">" else bound
            low = limit if low is None else max(low, limit)
    return low, high


# ---------------------------------------------------------------- the parser

_LEXEME = re.compile(r"(?P<int>[0-9]+)|(?P<name>[A-Za-z_][A-Za-z0-9_]*)|'(?P<slug>[^']*)'|"
                     r"(?P<op><=|>=|==|!=|<|>|\+|-|\(|\))")
_KEY = re.compile(r"[a-z][a-z0-9_]*")
_SLUG = re.compile(r"[a-z0-9_]+")
_REGISTER = re.compile(r"r[0-9]+")
_CMP = ("<", "<=", "==", "!=", ">=", ">")
_WORDS = ("and", "or")


@dataclass(frozen=True, slots=True)
class KeyInfo:
    """What the parser knows of a key: scale and unit for the type rules, and slug -> raw for an enum key."""

    scale: float
    unit: str | None
    enum: Mapping[str, int] | None


class ExprError(ValueError):
    """An expression that does not parse, names an unknown key or breaks a type rule."""


@dataclass(frozen=True, slots=True)
class _Slug:
    name: str


type _Operand = Term | _Slug


def _tokens(src: str) -> list[tuple[str, str]]:
    tokens, pos = [], 0
    while pos < len(src):
        if src[pos].isspace():
            pos += 1
            continue
        match = _LEXEME.match(src, pos)
        if match is None:
            raise ExprError(f"unexpected {src[pos]!r} at {pos}")
        kind = match.lastgroup or ""
        tokens.append((kind, match.group(kind)))
        pos = match.end()
    return tokens


def _join(cls: type[All] | type[AnyOf], parts: list[Pred]) -> Pred:
    if len(parts) == 1:
        return parts[0]
    return cls(tuple(sub for part in parts for sub in (part.parts if isinstance(part, cls) else (part,))))


def _base(term: _Operand) -> Key | Lit | _Slug:
    return _base(term.left) if isinstance(term, Sum) else term


class _Parser:
    def __init__(self, src: str, keys: Mapping[str, KeyInfo]) -> None:
        self._tokens = _tokens(src)
        self._at = 0
        self._keys = keys

    def _peek(self) -> str | None:
        return self._tokens[self._at][1] if self._at < len(self._tokens) else None

    def _next(self) -> tuple[str, str]:
        if self._at >= len(self._tokens):
            raise ExprError("unexpected end")
        self._at += 1
        return self._tokens[self._at - 1]

    def parse(self) -> Pred:
        """The predicate of the whole source; trailing tokens are an error."""
        pred = self._disj()
        if self._at < len(self._tokens):
            raise ExprError(f"unexpected {self._peek()!r}")
        return pred

    def _disj(self) -> Pred:
        parts = [self._conj()]
        while self._peek() == "or":
            self._next()
            parts.append(self._conj())
        return _join(AnyOf, parts)

    def _conj(self) -> Pred:
        parts = [self._cmp()]
        while self._peek() == "and":
            self._next()
            parts.append(self._cmp())
        return _join(All, parts)

    def _cmp(self) -> Pred:
        if self._peek() == "(":
            self._next()
            pred = self._disj()
            if self._next()[1] != ")":
                raise ExprError("expected ')'")
            return pred
        terms, ops = [self._sum()], []
        while self._peek() in _CMP:
            ops.append(self._next()[1])
            terms.append(self._sum())
        if not ops:
            raise ExprError(f"expected a comparison after {self._tokens[self._at - 1][1]!r}")
        return _join(All, [self._compare(left, op, right) for left, op, right in zip(terms, ops, terms[1:])])

    def _sum(self) -> _Operand:
        term = self._term()
        while self._peek() in ("+", "-"):
            op = self._next()[1]
            base = _base(term)
            if isinstance(base, _Slug) or isinstance(base, Key) and self._keys[base.name].enum is not None:
                raise ExprError("offsets apply to numeric keys only")
            term = Sum(term, op, Lit(self._int()))
        return term

    def _int(self) -> int:
        kind, text = self._next()
        if text == "-":
            kind, text = self._next()
            text = "-" + text
        if kind != "int":
            raise ExprError(f"expected an integer, got {text!r}")
        return int(text)

    def _term(self) -> _Operand:
        if self._at >= len(self._tokens):
            raise ExprError("unexpected end")
        kind, text = self._tokens[self._at]
        if kind == "int" or text == "-":
            return Lit(self._int())
        self._next()
        if kind == "slug":
            if not _SLUG.fullmatch(text):
                raise ExprError(f"invalid slug {text!r}")
            return _Slug(text)
        if kind != "name" or text in _WORDS:
            raise ExprError(f"unexpected {text!r}")
        if _REGISTER.fullmatch(text):
            raise ExprError(f"{text}: register numbers are not keys")
        if not _KEY.fullmatch(text) or text not in self._keys:
            raise ExprError(f"unknown key {text!r}")
        return Key(text)

    def _compare(self, left: _Operand, op: str, right: _Operand) -> Cmp:
        lbase, rbase = _base(left), _base(right)
        if not isinstance(lbase, Key) and not isinstance(rbase, Key):
            raise ExprError("a comparison needs a key")
        if isinstance(lbase, Key) and isinstance(rbase, Key):
            linfo, rinfo = self._keys[lbase.name], self._keys[rbase.name]
            if linfo.enum is not None or rinfo.enum is not None:
                raise ExprError(f"{lbase.name} {op} {rbase.name}: an enum key compares only with a literal")
            if (linfo.scale, linfo.unit) != (rinfo.scale, rinfo.unit):
                raise ExprError(f"{lbase.name} {op} {rbase.name}: compared keys need the same scale and unit")
        return Cmp(self._resolve(left, rbase), op, self._resolve(right, lbase))

    def _resolve(self, term: _Operand, other: Key | Lit | _Slug) -> Term:
        if not isinstance(term, _Slug):
            return term
        if not isinstance(other, Key) or (enum := self._keys[other.name].enum) is None:
            raise ExprError(f"'{term.name}': a slug compares only with an enum key")
        if term.name not in enum:
            raise ExprError(f"'{term.name}' is not a value of {other.name}")
        return Lit(enum[term.name])


def parse(src: str, *, keys: Mapping[str, KeyInfo]) -> Pred:
    """Parse a profile expression into the predicate AST; every key must be one of `keys` (raises ExprError)."""
    try:
        return _Parser(src, keys).parse()
    except ExprError as err:
        raise ExprError(f"{src!r}: {err}") from None
