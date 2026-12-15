"""Issue 326: agent and reference docs must resolve the main repo root with
`git worktree list --porcelain`, because splitting the plain listing on the first space
truncates any checkout path that contains a space (routine on macOS)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_BAD = re.compile(r"worktree list[^\n`]*\|[^\n`]*awk\s+'\{print \$1\}'")

_BAD = re.compile(r"worktree list[^\n`]*\|[^\n`]*(awk\s+'(NR==1)?\{print \$1\}'|cut\s+-d)")  # scans agents/, skills/, references/ only
def _docs():
    for sub in ("agents", "skills", "references"):
        yield from (ROOT / sub).rglob("*.md")


def test_no_doc_splits_worktree_list_on_whitespace():
    offenders = [str(p.relative_to(ROOT)) for p in _docs() if _BAD.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


def test_detector_still_catches_the_old_form():
    assert _BAD.search("git worktree list | head -n1 | awk '{print $1}'")
    assert not _BAD.search("git worktree list --porcelain | sed -n '1s/^worktree //p'")
