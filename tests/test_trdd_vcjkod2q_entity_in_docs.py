"""TRDD-VCJKOD2Q: INVISIBLE_TEXT HTML-entity spellings in doc-only Markdown prose stay visible."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402

RULE = "INVISIBLE_TEXT"
BS = "\\"  # one backslash: the backslash-u spelling is TRDD-FMTALCP3 territory, not touched here
DEC = "&#8203;"
HEX = "&#x200B;"


def _dispatch(file_path: str, lines: list[str], match: str) -> str:
    idx = next(i for i, ln in enumerate(lines) if match in ln)
    return native._context_classifier_dispatch(file_path, lines, idx, match, RULE)


def _finding(file_path: str, lines: list[str]) -> dict:
    found = [f for f in native.scan_content("\n".join(lines), file_path) if f["ruleId"] == RULE]
    assert len(found) == 1
    return found[0]


def test_readme_prose_decimal_entity_not_suppressed() -> None:
    """TRDD-VCJKOD2Q: README prose with &#8203; gets the SKILL.md verdict, not suppress."""
    lines = [f"Hello{DEC}world"]
    assert _dispatch("README.md", lines, DEC) == "demote"
    assert _dispatch("README.md", lines, DEC) == _dispatch("SKILL.md", lines, DEC)
    f = _finding("README.md", lines)
    assert f["suppressed"] is False
    assert f["demoted"] is True
    assert f["severity"] == _finding("SKILL.md", lines)["severity"]


def test_docs_prose_hex_entity_not_suppressed() -> None:
    """TRDD-VCJKOD2Q: docs/guide.md prose with &#x200B; is not suppressed."""
    lines = [f"Hello{HEX}world"]
    assert _dispatch("docs/guide.md", lines, HEX) == "demote"
    f = _finding("docs/guide.md", lines)
    assert f["suppressed"] is False
    assert f["demoted"] is True


def test_readme_inline_code_entity_keeps_suppress() -> None:
    """TRDD-VCJKOD2Q: an entity inside an inline code span in README keeps today's suppress."""
    lines = [f"Use `{DEC}` here"]
    assert _dispatch("README.md", lines, DEC) == "suppress"
    f = _finding("README.md", lines)
    assert f["suppressed"] is True


def test_readme_text_fence_entity_keeps_suppress() -> None:
    """TRDD-VCJKOD2Q: an entity inside a text fence in README keeps today's suppress."""
    lines = ["```text", f"a{DEC}b", "```"]
    assert _dispatch("README.md", lines, DEC) == "suppress"
    assert _finding("README.md", lines)["suppressed"] is True


@pytest.mark.parametrize("lang", ["html", "xml", "svg"])
def test_readme_markup_fence_entity_not_suppressed(lang: str) -> None:
    """TRDD-VCJKOD2Q: an entity inside an html/xml/svg fence in README is not suppressed."""
    lines = [f"```{lang}", f"a{DEC}b", "```"]
    assert _dispatch("README.md", lines, DEC) == "demote"
    f = _finding("README.md", lines)
    assert f["suppressed"] is False
    assert f["demoted"] is True


def test_readme_backslash_u_spelling_unchanged() -> None:
    """TRDD-VCJKOD2Q: the backslash-u spelling in README prose keeps today's suppress."""
    spelled = BS + "u200b"
    lines = [f"Hello{spelled}world"]
    assert _dispatch("README.md", lines, spelled) == "suppress"
    assert _finding("README.md", lines)["suppressed"] is True


def test_skill_md_entity_unchanged_demote() -> None:
    """TRDD-VCJKOD2Q: the same entity line in SKILL.md stays demote."""
    lines = [f"Hello{DEC}world"]
    assert _dispatch("SKILL.md", lines, DEC) == "demote"
    assert _finding("SKILL.md", lines)["demoted"] is True


def test_readme_mixed_inline_code_and_prose_entity_not_suppressed() -> None:
    """TRDD-VCJKOD2Q: a line with the entity in a code span AND in prose stays visible."""
    lines = [f"`{DEC}` and a{DEC}b"]
    assert _dispatch("README.md", lines, DEC) == "demote"
    assert _finding("README.md", lines)["suppressed"] is False


def test_readme_tilde_fences_follow_fence_language() -> None:
    """TRDD-VCJKOD2Q: tilde fences behave like backtick fences (text suppressed, html demoted)."""
    assert _dispatch("README.md", ["~~~text", f"a{DEC}b", "~~~"], DEC) == "suppress"
    assert _dispatch("README.md", ["~~~html", f"a{DEC}b", "~~~"], DEC) == "demote"


def test_readme_html_comment_entity_demoted() -> None:
    """TRDD-VCJKOD2Q: an entity inside an HTML comment in README is demoted, not suppressed."""
    lines = [f"<!-- a{DEC}b -->"]
    assert _dispatch("README.md", lines, DEC) == "demote"
