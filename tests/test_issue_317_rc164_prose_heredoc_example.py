"""Issue 317: RC-164 reads a prose sentence that only names a heredoc command as an example as a write."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_inplugin_write_guard import inplugin_script_write_findings  # noqa: E402


def _findings(tmp_path: Path, text: str, rel: str) -> list:
    return inplugin_script_write_findings(text, rel, tmp_path)


# The sentence from the reporter's design card (line 22), reproduced on 5.38.0.
_EXAMPLE = (
    "(2) quoted-heredoc data bodies not floored (git commit -m \"$(cat <<'EOF' ... EOF)\" "
    "and cat > s.sh <<'EOF'), keeping the body when it feeds a shell or interpreter.\n"
)


def test_a_sentence_that_names_the_heredoc_as_an_example_is_not_a_write(tmp_path: Path) -> None:
    assert _findings(tmp_path, _EXAMPLE, "design/tasks/card.md") == []


def test_the_same_sentence_in_a_skill_file_keeps_firing(tmp_path: Path) -> None:
    # A skill is loaded as instructions: the parenthetical cannot be told from an instruction there.
    assert _findings(tmp_path, _EXAMPLE, "skills/x/SKILL.md") != []


def test_a_parenthetical_imperative_in_every_instruction_surface_keeps_firing(tmp_path: Path) -> None:
    text = "Create the helper (cat > run.sh <<'EOF'), then paste the body of the script.\n"
    for rel in ("skills/x/SKILL.md", "skills/x/references/a.md", "agents/a.md", "commands/c.md", "rules/r.md", "CLAUDE.md", "docs/SKILL.md"):
        assert _findings(tmp_path, text, rel) != [], rel


def test_a_parenthetical_in_a_design_card_is_still_a_mention(tmp_path: Path) -> None:
    text = "Create the helper (cat > run.sh <<'EOF'), then paste the body of the script.\n"
    assert _findings(tmp_path, text, "design/tasks/card.md") == []


def test_the_instruction_folder_list_is_a_heuristic_on_whole_path_segments(tmp_path: Path) -> None:
    # Only a whole folder segment counts: a file name that merely contains the word is not an
    # instruction surface, so the parenthetical stays a mention there. A data folder that happens
    # to be named like an instruction folder fires (fail closed).
    text = "Create the helper (cat > run.sh <<'EOF'), then paste the body of the script.\n"
    for rel in ("src/skills_notes.md", "docs/guide.md", "design/specs/a.md"):
        assert _findings(tmp_path, text, rel) == [], rel
    for rel in ("data/rules/x.md", "data/agents/x.md"):
        assert _findings(tmp_path, text, rel) != [], rel


def test_a_prose_line_that_ends_with_the_opener_keeps_firing(tmp_path: Path) -> None:
    text = "Write the helper with cat > run.sh <<'EOF'\n#!/bin/sh\necho hi\nEOF\n"
    assert _findings(tmp_path, text, "skills/x/SKILL.md") != []


def test_a_prose_opener_followed_by_a_shell_operator_keeps_firing(tmp_path: Path) -> None:
    text = "Run cat > run.sh <<'EOF' && chmod +x run.sh\n#!/bin/sh\nEOF\n"
    assert _findings(tmp_path, text, "skills/x/SKILL.md") != []


def test_a_heredoc_in_a_fence_keeps_firing(tmp_path: Path) -> None:
    text = "Steps:\n\n```bash\ncat > run.sh <<'EOF'\n#!/bin/sh\necho hi\nEOF\n```\n"
    assert _findings(tmp_path, text, "skills/x/SKILL.md") != []


def test_a_fenced_opener_with_a_trailing_comma_still_fires(tmp_path: Path) -> None:
    # The sentence-punctuation rule applies to prose only; a fence is shell and is judged as before.
    text = "```bash\ncat > run.sh <<'EOF', x\n#!/bin/sh\nEOF\n```\n"
    assert _findings(tmp_path, text, "skills/x/SKILL.md") != []


def test_an_instruction_with_a_comma_right_after_the_opener_keeps_firing(tmp_path: Path) -> None:
    text = "Write cat > run.sh <<'EOF', then paste the body of the script.\n"
    assert _findings(tmp_path, text, "skills/x/SKILL.md") != []


def test_an_instruction_in_a_code_span_with_a_comma_keeps_firing(tmp_path: Path) -> None:
    text = "Run `cat > run.sh <<'EOF'`, then paste the body.\n"
    assert _findings(tmp_path, text, "skills/x/SKILL.md") != []
