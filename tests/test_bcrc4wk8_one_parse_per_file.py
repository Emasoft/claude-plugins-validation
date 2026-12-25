"""TRDD-BCRC4WK8: the native audit parses a Python file once, however many findings it has."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import _skillaudit_python_context as py  # noqa: E402
import cpv_skillaudit_native as native  # noqa: E402

SOURCE = "import os, sys\na = sys.argv[1]\n" + "".join(f"def f{n}():\n    os.system(a)\n    x = ['b', {n}]\n" for n in range(60))


def test_the_kept_nodes_are_those_of_a_walk() -> None:
    first, second = ast.parse(SOURCE), ast.parse("x = [1]\n")
    for tree in (first, second, first):
        assert [id(node) for node in py._nodes(tree)] == [id(node) for node in ast.walk(tree)]


def test_many_findings_need_few_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    real, parsed = ast.parse, []

    def noting(source: str, *more: object, **named: object) -> ast.AST:
        parsed.append(source)
        return real(source, *more, **named)

    monkeypatch.setattr(py.ast, "parse", noting)
    py._parsed.cache_clear()
    findings = native.scan_content(SOURCE, "a.py")
    assert sum(f["ruleId"] == "SHELL_EXEC" and not f["suppressed"] for f in findings) == 60
    assert parsed.count(SOURCE) < 10


def test_no_judgement_changes_the_shared_tree() -> None:
    before = ast.dump(ast.parse(SOURCE), include_attributes=True)
    native.scan_content(SOURCE, "a.py")
    assert ast.dump(py._parsed(SOURCE), include_attributes=True) == before
