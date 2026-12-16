"""Issue #322 item 3: a made-up home account in a Markdown document is not a leaked machine path.

The same path in code, and a real-looking account in Markdown, still report MAJOR.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cpv_validation_common import (  # noqa: E402
    ValidationReport,
    validate_no_absolute_paths,
)


def _majors(rel: str, text: str) -> list[str]:
    root = Path(tempfile.mkdtemp())
    f = root / rel
    f.parent.mkdir(parents=True)
    f.write_text(text, encoding="utf-8")
    report = ValidationReport()
    validate_no_absolute_paths(root, report)
    return [r.message for r in report.results if r.level == "MAJOR" and "Absolute path" in r.message]


@pytest.mark.parametrize("account", ["u", "tester", "someone"])
def test_placeholder_account_in_markdown_is_not_flagged(account: str) -> None:
    assert _majors("design/tasks/card.md", f"Input: /Users/{account}/proj/src/a.ts\n") == []


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        ("design/tasks/card.md", "Leak: /Users/realperson/proj/a.ts\n"),
        ("design/tasks/card.md", "Leak: /Users/dev/proj/a.ts\n"),  # dev stays a real-looking login (issue 257)
        ("src/a.py", "p = '/Users/u/proj/a.ts'\n"),
        ("hooks/run.sh", "cd /Users/u/proj\n"),
    ],
)
def test_real_account_or_code_still_flagged(rel: str, text: str) -> None:
    assert _majors(rel, text), (rel, text)
