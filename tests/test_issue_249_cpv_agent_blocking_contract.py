"""Issue #249: cpv-agent must dispatch the fixer at the strict gate, or list each finding with its route.

The contract lives in agents/cpv-agent.md, section "Blocking findings: dispatch the fixer, or
list the remedies", plus the loop-discipline section. These tests pin the load-bearing clauses
so a later edit cannot silently drop one. Two-sided: the checker passes on the shipped file
and reports a violation for each clause removed from a copy. The script the contract tells the
agent to run (cpv_fix_loop_state.py) must accept the exact subcommands and flags it names.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_FILE = REPO_ROOT / "agents" / "cpv-agent.md"
LOOP_STATE_SCRIPT = REPO_ROOT / "scripts" / "cpv_fix_loop_state.py"

BLOCKING_HEADING = "## Blocking findings: dispatch the fixer, or list the remedies"
LOOP_HEADING = "## Iterate to a clean, green result (loop discipline)"

# (clause id, exact text that must appear inside the blocking-findings section)
BLOCKING_CLAUSES: tuple[tuple[str, str], ...] = (
    ("stop-is-not-valid", "stopping to report is NOT a valid outcome while edits are allowed"),
    ("demoted-nits-block", "`(demoted, needs review)` NITs"),
    ("dispatch-fixer", "Dispatch `cpv-plugin-fixer-agent` on the blocking findings"),
    ("fixer-only-editor", "you never edit a plugin file yourself"),
    ("loop-reset", 'cpv_fix_loop_state.py" reset --state'),
    ("loop-record", "record --state <loopstate.json> --findings <report.json>"),
    ("rescan", "Re-scan after each fixer pass"),
    ("blocked-lists-each", "Return `[BLOCKED]` listing EACH blocking finding (rule id, file:line)"),
    ("name-constraint", "State up front which constraint"),
    ("no-unexemptable", '**Never call a finding "unexemptable"**'),
    ("no-bypass-routes", "`exclude_paths`, or plugin-side configuration as a route"),
)

# (clause id, exact text that must appear inside the loop-discipline section)
LOOP_CLAUSES: tuple[tuple[str, str], ...] = (
    ("own-final-scan", "verify with your OWN final `--strict` scan"),
    ("cycle-goes-deeper", "A `CYCLE` verdict means switch to a DEEPER root-cause remediation, NOT give up"),
    (
        "blocked-only-on-repeat",
        "return `[BLOCKED]` (never `[DONE]`) ONLY when the SAME cycle recurs after that deeper fix",
    ),
)


def _section(text: str, heading: str) -> str | None:
    """Body of the level-2 section ``heading`` (up to the next level-2 heading), or None."""
    lines = text.splitlines()
    try:
        start = lines.index(heading)
    except ValueError:
        return None
    body: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        body.append(line)
    return "\n".join(body)


def contract_violations(text: str) -> list[str]:
    """Clause ids of the #249 contract missing from ``text`` (empty list = contract intact)."""
    missing: list[str] = []
    for heading, clauses in ((BLOCKING_HEADING, BLOCKING_CLAUSES), (LOOP_HEADING, LOOP_CLAUSES)):
        body = _section(text, heading)
        if body is None:
            missing.append(f"section:{heading}")
            continue
        missing.extend(cid for cid, needle in clauses if needle not in body)
    return missing


def _agent_text() -> str:
    return AGENT_FILE.read_text(encoding="utf-8")


def test_shipped_cpv_agent_carries_the_whole_contract() -> None:
    assert contract_violations(_agent_text()) == []


@pytest.mark.parametrize(
    "cid,needle", BLOCKING_CLAUSES + LOOP_CLAUSES, ids=[c for c, _ in BLOCKING_CLAUSES + LOOP_CLAUSES]
)
def test_dropping_a_clause_is_detected(cid: str, needle: str) -> None:
    text = _agent_text()
    assert needle in text, f"fixture precondition: clause {cid} not found verbatim"
    assert cid in contract_violations(text.replace(needle, ""))


@pytest.mark.parametrize("heading", [BLOCKING_HEADING, LOOP_HEADING])
def test_dropping_a_section_heading_is_detected(heading: str) -> None:
    mutated = _agent_text().replace(heading, "## Renamed section")
    assert f"section:{heading}" in contract_violations(mutated)


def test_clause_moved_out_of_its_section_is_detected() -> None:
    """A clause that survives only in ANOTHER section does not satisfy the contract."""
    text = _agent_text()
    needle = dict(BLOCKING_CLAUSES)["dispatch-fixer"]
    moved = text.replace(needle, "").replace("## Rules", "## Rules\n\n" + needle, 1)
    assert needle in moved
    assert "dispatch-fixer" in contract_violations(moved)


def _loop_state_help(*args: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-I", str(LOOP_STATE_SCRIPT), *args, "--help"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_loop_state_script_accepts_the_commands_the_contract_names() -> None:
    assert LOOP_STATE_SCRIPT.is_file()
    top = _loop_state_help()
    assert "reset" in top and "record" in top
    assert "--state" in _loop_state_help("reset")
    record = _loop_state_help("record")
    assert "--state" in record and "--findings" in record
