"""INV10: placeholders carry values, never English prose.

A placeholder value written as a literal (a string, an f-string, a concatenation) that contains a letter is
prose, unless it is a URL or an absolute path. Values from variables, `core.i18n` formatters and server-rendered
label builders pass; the translation files hold every word.
"""
from __future__ import annotations

import ast

from . import call_name, package_files, parse, rel

KEYWORDS = frozenset({"translation_placeholders", "description_placeholders", "placeholders"})
# the calls that also take their placeholders positionally: (index of that argument)
POSITIONAL = {"ha_error": 2, "AbortFlow": 1}


def _is_prose(text: str) -> bool:
    return any(char.isalpha() for char in text) and "://" not in text and not text.startswith("/")


def prose(node: ast.AST) -> bool:
    """True when a placeholder value is literal text with words."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _is_prose(node.value)
    if isinstance(node, ast.JoinedStr):
        literal = "".join(part.value for part in node.values if isinstance(part, ast.Constant))
        return _is_prose(literal)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return prose(node.left) or prose(node.right)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return prose(node.func.value)
    return False


def _values(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.Dict):
        return list(node.values)
    if isinstance(node, ast.Call) and call_name(node) == "dict":
        return [keyword.value for keyword in node.keywords]
    return []


def test_no_prose_in_placeholders() -> None:
    """No placeholder mapping of the package holds literal prose."""
    problems = []
    for path in package_files():
        for node in ast.walk(parse(path)):
            if not isinstance(node, ast.Call):
                continue
            mappings = [keyword.value for keyword in node.keywords if keyword.arg in KEYWORDS]
            mappings += [node.args[at] for name, at in POSITIONAL.items()
                         if call_name(node) == name and len(node.args) > at]
            problems += [f"{rel(path)}:{value.lineno}: literal prose as a placeholder"
                         for mapping in mappings for value in _values(mapping) if prose(value)]
    assert not problems, "\n".join(problems)
