"""Issue #281: a ` > ` between plain words in Markdown prose is a breadcrumb separator.

A real redirect (known producer, path, quote, one-word command, or a destination that
ends the command) still fires, in prose and in a shell fence.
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

from cpv_inplugin_write_guard import inplugin_script_write_findings  # noqa: E402


def _rows(text: str, rel: str = "design/tasks/card.md") -> list:
    return inplugin_script_write_findings(text, rel, Path(tempfile.mkdtemp()))


@pytest.mark.parametrize(
    "line",
    [
        "suite name > index.ts builds something\n",
        "- G8 log 4287 src/a.test.ts :: enabled: false gates x: ... (same ready fixture as the control) > index.ts builds the dispatch window, and it does not arm\n",
    ],
)
def test_breadcrumb_separator_in_prose_is_not_a_redirect(line: str) -> None:
    assert _rows(line) == []


@pytest.mark.parametrize(
    "line",
    [
        "run echo 'x' > index.ts to create it\n",  # known producer
        "run ./gen.sh > index.ts then\n",  # path on the left
        "gen > index.ts then\n",  # one word on the left
        'say "hello there" > index.ts then\n',  # quote among the last words
        "suite name > index.ts\n",  # destination ends the line
        "cat notes > index.ts and done\n",  # producer in the window
    ],
)
def test_real_redirects_in_prose_still_fire(line: str) -> None:
    assert _rows(line), line


def test_redirect_in_a_shell_fence_still_fires() -> None:
    assert _rows("```bash\nsuite name > index.ts builds\n```\n")
