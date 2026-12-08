r"""Regression tests for issue #291 — REGEX_DOS false positive on a literal-separator
repeat group nested inside another (un-repeated) group.

Catalog pattern 2 matches from the OUTERMOST ``(`` whose ``[^)]*`` reaches ``+)`` + a
quantifier, so ``macos(?:[-_][a-z]+(?:-[a-z]+)*)?`` is reported although the inner group
starts with a mandatory ``-`` no other token in it can match (linear time). Every
genuinely catastrophic shape, including one that shares a line with a safe regex, MUST
keep firing.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _skillaudit_typescript_context as tsctx  # noqa: E402
from cpv_skillaudit_native import scan_content  # noqa: E402

_SAFE = r"/macos(?:[-_][a-z]+(?:-[a-z]+)*)?/"


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _redos_hits(content: str) -> list[dict]:
    """Actionable (non-suppressed) REGEX_DOS findings for ``content``."""
    return [
        f for f in scan_content(content, "scripts/x.ts") if f.get("ruleId") == "REGEX_DOS" and not f.get("suppressed")
    ]


@pytest.mark.parametrize(
    "src",
    [
        r"const A = 'macos(?:[-_][a-z]+(?:-[a-z]+)*)?';",
        r"const A = /macos(?:[-_][a-z]+(?:-[a-z]+)*)?/;",
        r"const A = /\b(?:\d+(?:\.\d+)*\s+beta|this beta)\b/i;",
        r"const A = /^\d+(?:\.\d+)*$/;",
        r"const A = /\b\d+(?:\.\d+)*\s+beta\b|\bthis beta\b/i;",
        rf"const A = {_SAFE}, B = /^v?\d+(?:\.\d+)*$/;",
    ],
)
def test_nested_literal_separator_group_is_not_redos(src: str) -> None:
    """A delimiter-anchored repeat group nested in un-repeated groups yields no REGEX_DOS."""
    assert not _redos_hits(src), f"must not fire REGEX_DOS: {_redos_hits(src)!r}"


@pytest.mark.parametrize(
    "src",
    [
        r"const E = /^(a+)+$/;",
        r"const E = /^x(?:(a+)+)?$/;",
        r"const E = /^x(?:-[a-z-]+)*$/;",
        r"const E = /^(?:y(?:-[a-z-]+)*)?$/;",
        r"const E = /^(?:-[a-z]+(?:-[a-z]+)*)*$/;",
        r"const E = /^((?:\.\d+)*)*$/;",
        r"const E = /^(?:(\.\d+)*)+$/;",
        r"const E = /^x(-[a-z-_]+)*$/;",
        rf"const E = {_SAFE}, B = /^(a+)+$/;",
        rf"const E = /^(a+)+$/, B = {_SAFE};",
        rf"const E = {_SAFE}, B = /^x(?:-[a-z-]+)*$/;",
        rf"const E = {_SAFE}, B = /^(?:-[a-z]+(?:-[a-z]+)*)*$/;",
        r"const E = /^(?:-[a-z]+(?:-[a-z]+)*){2,}$/;",
        rf"const E = /^(?:-[a-z]+(?:-[a-z]+)*){{2,}}$/, B = {_SAFE};",
        r"""const E = new RegExp(req.query.x + "macos(?:[-_][a-z]+(?:-[a-z]+)*)?");""",
    ],
)
def test_catastrophic_shapes_still_fire(src: str) -> None:
    """Catastrophic shapes, alone or sharing a line with a safe regex, keep firing REGEX_DOS."""
    assert _redos_hits(src), f"must still fire REGEX_DOS: {src}"


def _pattern2_hits(content: str, line: int | None = None) -> list[dict]:
    """Actionable REGEX_DOS findings of catalog pattern 2 (the shape the #291 clear judges)."""
    return [
        f
        for f in _redos_hits(content)
        if tsctx._REGEX_DOS_REPEAT_GROUP_RE.fullmatch(f.get("match", "")) and (line is None or f.get("line") == line)
    ]


@pytest.mark.parametrize(
    "src",
    [
        r"const A = /^v\d+(?:\.\d+)*(?:-[a-z]+)*$/;",
        r"const A = /^[a-z]+(?:-[a-z]+)*(?:\.\d+)*$/;",
        r"const S = /^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+)?$/;",
        r"const A = /macos(?:[-_][a-z]+(?:-[a-z]+)*)?(?:\.\d+)?/;",
    ],
)
def test_adjacent_groups_with_disjoint_delimiters_are_not_redos(src: str) -> None:
    """Issue #264(a) benign side: adjacent repeat groups whose delimiters no earlier group can match stay clear."""
    assert not _redos_hits(src), f"must not fire REGEX_DOS: {_redos_hits(src)!r}"


@pytest.mark.parametrize(
    "src",
    [
        r"const E = /^(-[a-z]+)*(-[a-z]+)*(-[a-z]+)*(-[a-z]+)*(-[a-z]+)*x/;",
        r"const E = /^(-[a-z]+)*(-[a-z]+)*$/;",
        r"const E = /^(-[a-z]+)*(\.\d+)*(-[a-z]+)*(\.\d+)*(-[a-z]+)*x/;",
        r"const E = /^(-[a-z]+)*(-[a-z]{1,3})*x/;",
        r"const E = /^(-[a-z.]+)*(\.[a-z]+)*$/;",
        r"const E = /^(-[a-z]+)*-?(-[a-z]+)*$/;",
        r"const E = /^(?:x(-[a-z]+)*)?(-[a-z]+)*$/;",
        r"const E = /^(-[a-z]+)*'?'?(-[a-z]+)*$/;",
        r"const E = /^(-[a-z]+)*x{99999999999}(-[a-z]+)*$/;",
    ],
)
def test_adjacent_overlapping_repeat_groups_fire(src: str) -> None:
    """Issue #264(a) FN: adjacent repeat groups an earlier group can also match are polynomial (n^k), so they fire."""
    assert _pattern2_hits(src), f"must fire REGEX_DOS: {src}"


@pytest.mark.parametrize(
    "src",
    [
        'const P = "^(-[a-z]+)*" +\n  "(-[a-z]+)*$";\n',
        'const P = "^(-[a-z]+)*"\n  + "(-[a-z]+)*$";\n',
    ],
)
def test_concatenated_line_repeat_group_fires(src: str) -> None:
    """Issue #264(a) FN: a line continued by ``+`` (its own end or the next line start) may join an adjacent group."""
    assert _pattern2_hits(src, line=1), f"line 1 must fire REGEX_DOS: {src!r}"


@pytest.mark.parametrize(
    "src",
    [
        'const E = new RegExp("(" +\n  "(-[a-z]+)*" +\n  ")*$");\n',
        'const E = new RegExp("(" +\n  "(-[a-z]+)*)*$");\n',
        'const E = new RegExp("("\n  + "(-[a-z]+)*"\n  + ")*$");\n',
        "const E = new RegExp(`(\n(-[a-z]+)*\n)*$`);\n",
    ],
)
def test_multiline_fragment_repeat_group_fires(src: str) -> None:
    """Issue #264(a) FN: a repeat group on one line of a multi-line regex can be repeated on another line, so it fires."""
    assert _pattern2_hits(src, line=2), f"line 2 must fire REGEX_DOS: {src!r}"


def test_pat2_copy_matches_catalog() -> None:
    """The classifier's copy of catalog REGEX_DOS pattern 2 equals the catalog string."""
    rules = json.loads((REPO / "scripts" / "rules" / "skillaudit_patterns.json").read_text(encoding="utf-8"))["rules"]
    patterns = next(r["patterns"] for r in rules if r["id"] == "REGEX_DOS")
    assert tsctx._REGEX_DOS_REPEAT_GROUP_RE.pattern == patterns[1]
