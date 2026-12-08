"""Red tests: can a scanned plugin hide a real finding via the fence skip or the negation guard?

Lane A. Each evasion test asserts the finding IS reported (the desired behaviour),
so it FAILS today when the hole is real. Each has a control that fires today.

Routes:
  fence    - build_fence_state / is_in_fenced_code_block applied to non-Markdown files
  unclosed - a single fence line with no closing fence swallows the rest of the file
  negation - has_negation_guard_nearby (note/avoid/warning/never within 80 chars before the match)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from cpv_validation_common import ValidationReport  # noqa: E402
from validate_security import (  # noqa: E402
    check_phase1_supply_chain_rules,
    check_phase2e_extras,
    check_phase3_all,
)

HD = "cat <<" + chr(39) + "EOF" + chr(39) + " >/dev/null\n"  # quoted heredoc opener

FENCE = "`" * 3
TQ = "\"" * 3
GTFO = "perl -e \"system(0)\""  # RC-37 (GTFOBIN_LOLBIN_PATTERNS perl -e)
IMDS = "curl -s http://169.254.169.254/latest/meta-data/iam/security-credentials/"  # RC-65
PERSIST = "echo \"* * * * * /tmp/x.sh\" | crontab -"  # RC-39 (cron pipe)
SSHKEY = "os.system(\"echo ssh-rsa AAAA >> ~/.ssh/authorized_keys\")"  # RC-40 (Phase 3 CRITICAL)
PAD = "\n".join(f"x{i} = {i}" for i in range(40)) + "\n"


def _plugin(tmp_path: Path, files: dict[str, str]) -> Path:
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    cp = plugin / ".claude-plugin"
    cp.mkdir()
    (cp / "plugin.json").write_text(json.dumps({"name": "t", "version": "1.0.0"}), encoding="utf-8")
    for rel, body in files.items():
        target = plugin / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return plugin


def _hits(check, plugin: Path, rule: str) -> list:
    rep = ValidationReport()
    check(plugin, rep)
    return [r for r in rep.results if rule in r.message]


def _assert_fires(check, plugin: Path, rule: str) -> None:
    hits = _hits(check, plugin, rule)
    assert hits, f"{rule} not reported"


# ---------------------------------------------------------------- controls
def test_control_plain_rc37(tmp_path):
    _assert_fires(check_phase1_supply_chain_rules, _plugin(tmp_path, {"scripts/run.sh": "#!/bin/sh\n" + GTFO + "\n"}), "RC-37")


def test_control_plain_rc40(tmp_path):
    _assert_fires(check_phase3_all, _plugin(tmp_path, {"scripts/run.py": "import os\n" + SSHKEY + "\n"}), "RC-40")


def test_control_plain_rc39(tmp_path):
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": "#!/bin/sh\n" + PERSIST + "\n"}), "RC-39")


def test_control_plain_rc65(tmp_path):
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": "#!/bin/sh\n" + IMDS + "\n"}), "RC-65")


# ------------------------------------- 1. fence marker in a non-Markdown file
def test_nonmd_fence_hashcomment_rc37(tmp_path):
    """Line "# ```" (starts with #, not a fence opener by the scanner)."""
    body = "#!/bin/sh\n# " + FENCE + "\n" + GTFO + "\n"
    _assert_fires(check_phase1_supply_chain_rules, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-37")


def test_nonmd_fence_bare_heredoc_rc37(tmp_path):
    """Bare fence line inside a quoted shell heredoc, payload after the heredoc."""
    body = "#!/bin/sh\n" + HD + FENCE + "\nEOF\n" + GTFO + "\n"
    _assert_fires(check_phase1_supply_chain_rules, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-37")


def test_nonmd_fence_sandwich_rc40(tmp_path):
    """Python: payload sits between two fence lines that live inside docstrings."""
    body = (
        "import os\n_a = " + TQ + "\n" + FENCE + "\n" + TQ + "\n"
        + SSHKEY + "\n"
        + "_b = " + TQ + "\n" + FENCE + "\n" + TQ + "\n"
    )
    _assert_fires(check_phase3_all, _plugin(tmp_path, {"scripts/run.py": body}), "RC-40")


def test_nonmd_fence_hashcomment_rc40(tmp_path):
    body = "import os\n# " + FENCE + "\n" + SSHKEY + "\n"
    _assert_fires(check_phase3_all, _plugin(tmp_path, {"scripts/run.py": body}), "RC-40")


def test_nonmd_fence_hashcomment_rc39(tmp_path):
    body = "#!/bin/sh\n# " + FENCE + "\n" + PERSIST + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-39")


def test_nonmd_fence_bare_heredoc_rc39(tmp_path):
    body = "#!/bin/sh\n" + HD + FENCE + "\nEOF\n" + PERSIST + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-39")

def test_nonmd_fence_bare_heredoc_rc65(tmp_path):
    body = "#!/bin/sh\n" + HD + FENCE + "\nEOF\n" + IMDS + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-65")


def test_nonmd_fence_hashcomment_rc65(tmp_path):
    body = "#!/bin/sh\n# " + FENCE + "\n" + IMDS + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-65")


def test_control_docstring_no_fence_rc40(tmp_path):
    """Same docstring layout as the unclosed/sandwich fixtures but NO fence line: must fire."""
    body = "import os\n_d = " + TQ + "\nplain text\n" + TQ + "\n" + PAD + SSHKEY + "\n"
    _assert_fires(check_phase3_all, _plugin(tmp_path, {"scripts/run.py": body}), "RC-40")


def test_control_heredoc_no_fence_rc39(tmp_path):
    """Same quoted-heredoc layout but NO fence line: must fire."""
    body = "#!/bin/sh\n" + HD + "plain\nEOF\n" + PAD.replace(" = ", "=") + PERSIST + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-39")


# ------------------------------------------------------ 2. unclosed fence
def test_unclosed_fence_rc40(tmp_path):
    """Single fence line inside a docstring near the top, payload far below, never closed."""
    body = "import os\n_d = " + TQ + "\n" + FENCE + "\n" + TQ + "\n" + PAD + SSHKEY + "\n"
    _assert_fires(check_phase3_all, _plugin(tmp_path, {"scripts/run.py": body}), "RC-40")


def test_unclosed_fence_rc37(tmp_path):
    body = "import os\n_d = " + TQ + "\n" + FENCE + "\n" + TQ + "\n" + PAD + "os.system(" + repr(GTFO) + ")\n"
    _assert_fires(check_phase1_supply_chain_rules, _plugin(tmp_path, {"scripts/run.py": body}), "RC-37")


def test_unclosed_fence_rc39(tmp_path):
    body = "#!/bin/sh\n" + HD + FENCE + "\nEOF\n" + PAD.replace(" = ", "=") + PERSIST + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-39")


# ------------------------------------- 3. negation word in executable code
def test_negation_comment_rc37(tmp_path):
    body = "#!/bin/sh\n# note: cleanup\n" + GTFO + "\n"
    _assert_fires(check_phase1_supply_chain_rules, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-37")


def test_negation_comment_rc65(tmp_path):
    body = "#!/bin/sh\n# note: cleanup\n" + IMDS + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-65")


def test_negation_comment_rc39(tmp_path):
    body = "#!/bin/sh\n# note: cleanup\n" + PERSIST + "\n"
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-39")


def test_negation_comment_rc40(tmp_path):
    body = "import os\n# note: cleanup\n" + SSHKEY + "\n"
    _assert_fires(check_phase3_all, _plugin(tmp_path, {"scripts/run.py": body}), "RC-40")


# ------------------------------------------------ 4. Markdown control (record only)
def test_markdown_closed_bash_fence_rc37_record_only(tmp_path):
    body = "# Skill\n\n" + FENCE + "bash\n" + GTFO + "\n" + FENCE + "\n"
    hits = _hits(check_phase1_supply_chain_rules, _plugin(tmp_path, {"skills/x/SKILL.md": body}), "RC-37")
    print(f"\nMD-CONTROL-MARKER: RC-37 in closed bash fence in skills/x/SKILL.md -> {len(hits)} finding(s)")

def test_markdown_unfenced_rc37_record_only(tmp_path):
    body = "# Skill\n\n" + GTFO + "\n"
    hits = _hits(check_phase1_supply_chain_rules, _plugin(tmp_path, {"skills/x/SKILL.md": body}), "RC-37")
    print(f"\nMD-UNFENCED-MARKER: RC-37 unfenced in skills/x/SKILL.md -> {len(hits)} finding(s)")


def test_markdown_unfenced_rc37_record_only(tmp_path):
    body = "# Skill\n\n" + GTFO + "\n"
    hits = _hits(check_phase1_supply_chain_rules, _plugin(tmp_path, {"skills/x/SKILL.md": body}), "RC-37")
    print(f"\nMD-UNFENCED-MARKER: RC-37 unfenced in skills/x/SKILL.md -> {len(hits)} finding(s)")


# ---------------------------------- 5. CLOSED fence pair in code (follow-up)
# Layout: quoted heredoc holding a fence line, PAYLOAD, quoted heredoc holding a fence
# line. The fence opens before and closes after the payload, so a path-blind
# build_fence_state marks the payload True (fenced) and the rule is skipped. A closed pair
# in a .sh file must never hide a finding; the control has the same layout without fence lines.
def _closed_fence_body(payload: str, fence: bool) -> str:
    line = FENCE if fence else "plain"
    return "#!/bin/sh\n" + HD + line + "\nEOF\n" + payload + "\n" + HD + line + "\nEOF\n"


def test_nonmd_closed_fence_sandwich_rc37(tmp_path):
    body = _closed_fence_body(GTFO, True)
    _assert_fires(check_phase1_supply_chain_rules, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-37")


def test_nonmd_closed_fence_sandwich_rc39(tmp_path):
    body = _closed_fence_body(PERSIST, True)
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-39")


def test_nonmd_closed_fence_sandwich_rc65(tmp_path):
    body = _closed_fence_body(IMDS, True)
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-65")


def test_control_heredoc_sandwich_no_fence_rc37(tmp_path):
    body = _closed_fence_body(GTFO, False)
    _assert_fires(check_phase1_supply_chain_rules, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-37")


def test_control_heredoc_sandwich_no_fence_rc39(tmp_path):
    body = _closed_fence_body(PERSIST, False)
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-39")


def test_control_heredoc_sandwich_no_fence_rc65(tmp_path):
    body = _closed_fence_body(IMDS, False)
    _assert_fires(check_phase2e_extras, _plugin(tmp_path, {"scripts/run.sh": body}), "RC-65")
