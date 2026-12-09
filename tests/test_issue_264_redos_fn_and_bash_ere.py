r"""Issue #264 — REGEX_DOS: close the open false negatives, then clear the bash
``=~`` false positive with a structural proof.

False negatives (timed in node 2026-12-09 on this host, one run each):
``/^(?:(?:\.\d+)+)+$/`` and ``/^((\.\d+)+)*$/`` are exponential (22 groups of
``.11`` + ``!``: 85 ms / 980 ms); ``/^[a-z-]+(-[a-z]+)*$/``,
``/^[\w-]+(-\w+)*$/`` and ``/^(\.\d+)*(\.\d+)*$/`` are quadratic (32,000
segments: 6 s / 7 s / 11 s). All were cleared before this change.

Bash: ``[[ "$1" =~ ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ ]]`` repeats a group that
starts with a ``-`` no other token can match, so it is linear on any engine.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cpv_skillaudit_native import scan_content  # noqa: E402


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _redos(content: str, path: str) -> list[dict]:
    """Actionable (non-suppressed) REGEX_DOS findings for ``content``."""
    return [f for f in scan_content(content, path) if f.get("ruleId") == "REGEX_DOS" and not f.get("suppressed")]


@pytest.mark.parametrize(
    "src",
    [
        r"const A = /^(?:(?:\.\d+)+)+$/;",
        r"const B = /^((\.\d+)+)*$/;",
        r"const C = /^(\.\d+)*(\.\d+)*(\.\d+)*x/;",
        r"const D = /^\d+(?:\.\d+)*(?:\.\d+)*$/;",
        r"const E = /^[a-z-]+(-[a-z]+)*$/;",
        r"const F = /^[\w-]+(-\w+)*$/;",
        r"const G = /^[a-z-]*x?(-[a-z]+)*$/;",
        'const H = new RegExp("(" + "(-[a-z]+)*" + ")*$");',
        # string form of the quadratic prefix and adjacent shapes
        'const I = new RegExp("^[a-z-]+(-[a-z]+)*$");',
        'const J = new RegExp("^(-[a-z]+)*(-[a-z]+)*$");',
        # an unbounded atom AFTER the group that can take its input (node, 32,000
        # segments: 1.7 s and 0.7 s)
        r"const K = /^x(-[a-z]+)*[a-z-]*$/;",
        r"const L = /^x(-[a-z]+)*[a-z]*$/;",
        # a quote inside the slash literal is an atom, not the literal end
        "const M = /^x(-[a-z]+)*'?[a-z-]*$/;",
        # case-folded overlap under an unread i flag
        r"const N = /^x(-[a-z]+)*[A-Z]*$/i;",
    ],
)
def test_ts_false_negatives_fire(src: str) -> None:
    """Exponential or quadratic shapes cleared before this change now fire (medium)."""
    hits = _redos(src, "hooks/x/logic.ts")
    assert hits, f"must fire REGEX_DOS: {src}"
    assert all(f.get("severity") == "medium" for f in hits), hits


@pytest.mark.parametrize(
    "src",
    [
        r"const V = /^\d+(?:\.\d+)*$/;",
        r"const V = /^\d+(?:\.\d+)+$/;",
        r"const N = /^[a-z][a-z0-9]*(-[a-z0-9]+)*$/;",
        r"const S = /^[a-z-]+_(-[a-z]+)*$/;",
        r"const P = /^(?:\/[^/]+)*$/;",
    ],
)
def test_ts_linear_shapes_stay_clear(src: str) -> None:
    """Separator-anchored repeats with a disjoint or separated prefix stay clear."""
    assert not _redos(src, "hooks/x/logic.ts"), _redos(src, "hooks/x/logic.ts")


@pytest.mark.parametrize(
    "line",
    [
        'if [[ "$1" =~ ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ ]]; then echo ok; fi',
        'if [[ ${#1} -le 64 && "$1" =~ ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ ]]; then echo ok; fi',
        "[[ $v =~ ^[0-9]+(\\.[0-9]+)*$ ]] && echo ok",
    ],
)
def test_bash_linear_ere_operand_is_clear(line: str) -> None:
    """The issue line and a dotted-number ERE draw no REGEX_DOS."""
    src = "#!/usr/bin/env bash\n" + line + "\n"
    assert not _redos(src, "skills/x/scripts/new-mod.sh"), _redos(src, "skills/x/scripts/new-mod.sh")


@pytest.mark.parametrize(
    "line",
    [
        '[[ "$1" =~ ^(a+)+$ ]] && echo bad',
        '[[ "$1" =~ ^x(-[a-z-_]+)*$ ]] && echo bad',
        '[[ "$1" =~ ^((-[a-z]+)*)*$ ]] && echo bad',
        '[[ "$1" =~ ^[a-z-]+(-[a-z]+)*$ ]] && echo bad',
        '[[ "$1" =~ ^[[:alpha:]]+(-[a-z]+)*$ ]] && echo bad',
        '[[ "$1" =~ ^\\d+(\\.\\d+)*$ ]] && echo bad',
        '[[ "$1" =~ "^(-[a-z]+)*$" ]] && echo bad',
        '[[ "$1" =~ ^[a-z]+(-[a-z]+)*$ && "$2" =~ ^(a+)+$ ]] && echo bad',
        're=\x27^(-[a-z]+)*(-[a-z]+)*$\x27; [[ "$1" =~ $re ]] && echo bad',
        '[[ "$1" =~ ^(-[a-z]+)*(-[a-z]+)*$ ]] && echo bad',
    ],
)
def test_bash_unprovable_or_catastrophic_ere_fires(line: str) -> None:
    """Catastrophic, quadratic or unprovable operands keep firing (medium)."""
    src = "#!/usr/bin/env bash\n" + line + "\n"
    hits = _redos(src, "skills/x/scripts/new-mod.sh")
    assert hits, f"must fire REGEX_DOS: {line}"
    assert all(f.get("severity") == "medium" for f in hits), hits
