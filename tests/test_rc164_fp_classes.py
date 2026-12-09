#!/usr/bin/env python3
"""Two-sided tests for the four RC-164 regex-path false-positive classes the
fleet census found once RC-164 reached the plugin gate (TRDD-3T170X2M), plus the
two coordinator follow-ups on 9795a4c0.

A — a markdown BLOCKQUOTE `>` read as a shell redirect.
B — a RELATIVE destination after the script changed directory.
C — a prose `chmod` in documentation.
D — `$1` / `$@` / `$*` positional parameters folded as literal relative paths.
+ `$0` outside a shell script, a truncated unquoted `$( … )` token, and JSON
  Lines data records (the remaining census shapes).
F1 — `printf/echo … > hook` + `chmod +x hook` (a NEW extensionless file) must
     keep firing after 9795a4c0's bare-word gate.
F2 — an unplaceable `os.chmod` argument is the T3 INFO advisory, never silence.

Every FP case has a malicious sibling that must still fire. Every needle is
DEVITALIZED (spliced in at runtime from `_GT` / `_CHMOD`): RC-164 now reaches
the plugin gate and scans this file too, so no source line may carry a literal
redirect or `chmod +x` — the string handed to the guard is byte-identical.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ["CPV_SCAN_CACHE"] = "0"

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_inplugin_write_guard as guard  # noqa: E402
import validate_security as vsec  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

_GT = ">"
_CHMOD = "chmod"
_CX = _CHMOD + " +x "  # "chmod +x "
_BLOCKING = ("critical", "major")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    plugin = tmp_path / "myplugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "myplugin", "version": "0.1.0"}')
    (plugin / "scripts").mkdir()
    (plugin / "scripts" / "existing.sh").write_text("#!/bin/sh\necho shipped\n")
    return plugin


def tiers(content: str, plugin_root: Path, rel: str) -> list[str]:
    return [f.tier for f in guard.inplugin_script_write_findings(content, rel, plugin_root)]


def blocking(content: str, plugin_root: Path, rel: str) -> list[str]:
    return [t for t in tiers(content, plugin_root, rel) if t in _BLOCKING]


def fence(lang: str, body: str) -> str:
    return "```" + lang + "\n" + body + "```\n"


# ════════════════════════════════════════════════════════════════════════
# A — blockquote
# ════════════════════════════════════════════════════════════════════════


class TestBlockquoteIsNotARedirect:
    @pytest.mark.parametrize(
        "line",
        [
            # ai-maestro-plugin skills/ama-prrd-*/SKILL.md TOC pointer (census)
            "  " + _GT + " resolve_pillar_scripts.sh — locate the scripts · get-prrd.py — read\n",
            # ai-maestro-visual-communicator SKILL.md TOC (the PASS→FAIL flip)
            "  " + _GT + " Mermaid.js — Diagramming Engine · Chart.js — Data Visualizations\n",
            # GOVERNANCE-RULES.md blockquote holding inline code
            _GT + " `aimaestro-agent.sh presence`, `aimaestro-agent.sh session user-input`, and\n",
            # nested blockquote
            _GT + " " + _GT + " gen.sh is the generator\n",
        ],
    )
    def test_blockquote_line_in_prose_is_silent(self, root: Path, line: str) -> None:
        assert tiers(line, root, "skills/x/SKILL.md") == []

    def test_same_redirect_inside_a_shell_fence_fires(self, root: Path) -> None:
        """Inside a fence a line-leading `>` IS a redirect (it creates the file)."""
        body = _GT + " resolve_pillar_scripts.sh\n"
        assert tiers(fence("bash", body), root, "skills/x/SKILL.md") == ["critical"]

    def test_plugin_root_redirect_in_a_shell_fence_fires(self, root: Path) -> None:
        body = "echo evil " + _GT + ' "$CLAUDE_PLUGIN_ROOT/hooks/x.sh"\n'
        assert tiers(fence("bash", body), root, "skills/x/SKILL.md") == ["critical"]

    def test_a_real_redirect_quoted_in_a_blockquote_still_fires(self, root: Path) -> None:
        """Stripping the MARKER keeps the quoted instruction judged."""
        line = _GT + " run: echo evil " + _GT + " $CLAUDE_PLUGIN_ROOT/hooks/x.sh\n"
        assert tiers(line, root, "skills/x/SKILL.md") == ["critical"]


# ════════════════════════════════════════════════════════════════════════
# B — working directory
# ════════════════════════════════════════════════════════════════════════


def _heredoc(dst: str) -> str:
    return "cat " + _GT + " " + dst + " <<'EOF'\nprint(1)\nEOF\n"


class TestRelativeWriteAfterCd:
    @pytest.mark.parametrize(
        "prologue",
        [
            'WORK="$(mktemp -d)"\ncd "$WORK"\n',
            'cd "$(mktemp -d)"\n',
            'cd "$1"\n',
            'cd "$PROJECT_NAME"\n',
            "cd /tmp/fixture\n",
            'pushd "$WORK"\n',
            'mkdir -p "$DIR" && cd "$DIR"\n',
        ],
    )
    def test_relative_heredoc_after_cd_is_silent(self, root: Path, prologue: str) -> None:
        assert tiers("#!/bin/sh\n" + prologue + _heredoc("gen.py"), root, "scripts/mk.sh") == []

    def test_same_write_without_cd_fires(self, root: Path) -> None:
        assert tiers("#!/bin/sh\n" + _heredoc("gen.py"), root, "scripts/mk.sh") == ["critical"]

    def test_cd_to_plugin_root_then_write_fires(self, root: Path) -> None:
        src = '#!/bin/sh\ncd "$CLAUDE_PLUGIN_ROOT"\n' + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_cd_to_own_dir_then_write_fires(self, root: Path) -> None:
        src = '#!/bin/sh\ncd "$(dirname "$0")"\n' + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    @pytest.mark.parametrize(
        "prologue",
        [
            'SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"\ncd "$SCRIPT_DIR"\n',
            'HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"\ncd "$HERE"\n',
            'PLUGIN="${CLAUDE_PLUGIN_ROOT:-/opt/fallback}"\ncd "$PLUGIN"\n',
            'export OUT="$CLAUDE_PLUGIN_DATA"\ncd "${OUT}"\n',
        ],
    )
    def test_cd_into_a_variable_holding_the_plugin_still_fires(
        self, root: Path, prologue: str
    ) -> None:
        """A cd whose variable provably holds an in-plugin dir keeps the cwd
        placeable — else the idiomatic `cd "$SCRIPT_DIR"` would silence every
        later relative in-plugin write (a false negative)."""
        assert tiers("#!/bin/sh\n" + prologue + _heredoc("gen.py"), root, "scripts/mk.sh") == [
            "critical"
        ]

    def test_cd_into_a_variable_defaulting_to_an_argument_is_silent(self, root: Path) -> None:
        """claude-code-settings make-fixture.sh (census): DIR="${1:-/tmp/…}"."""
        src = '#!/bin/sh\nDIR="${1:-/tmp/codex-skill-fixture}"\ncd "$DIR"\n' + _heredoc("counter.py")
        assert tiers(src, root, "scripts/mk.sh") == []

    def test_anchored_write_after_cd_still_fires(self, root: Path) -> None:
        src = '#!/bin/sh\ncd "$WORK"\n' + _heredoc('"$CLAUDE_PLUGIN_ROOT/hooks/x.py"')
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_subshell_cd_does_not_leak_to_the_next_line(self, root: Path) -> None:
        src = '#!/bin/sh\n(cd "$WORK" && make)\n' + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_command_substitution_cd_does_not_leak(self, root: Path) -> None:
        src = '#!/bin/sh\nD="$(cd "$(dirname "$0")/.." && pwd)"\n' + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_cd_inside_a_function_body_does_not_leak(self, root: Path) -> None:
        src = '#!/bin/sh\nbuild() {\n  cd "$WORK"\n  make\n}\n' + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_quoted_cd_is_not_a_cd(self, root: Path) -> None:
        src = '#!/bin/sh\necho "next; cd /tmp"\n' + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_popd_restores_the_plugin_root(self, root: Path) -> None:
        src = "#!/bin/sh\npushd /tmp\npopd\n" + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_cd_on_the_same_line_before_the_write(self, root: Path) -> None:
        src = '#!/bin/sh\ncd "$WORK" && ' + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == []

    def test_cd_inside_a_heredoc_body_is_content_not_a_cd(self, root: Path) -> None:
        src = "#!/bin/sh\ncat " + _GT + " /tmp/notes <<'EOF'\ncd /tmp\nEOF\n" + _heredoc("gen.py")
        assert tiers(src, root, "scripts/mk.sh") == ["critical"]

    def test_chmod_after_cd_is_silent_and_before_fires(self, root: Path) -> None:
        body = "mkdir -p bin\n" + _CX + "bin/codex\n"
        assert tiers('#!/bin/sh\ncd "$DIR"\n' + body, root, "scripts/mk.sh") == []
        assert tiers("#!/bin/sh\n" + body, root, "scripts/mk.sh") == ["critical"]

    def test_markdown_fence_cd_and_scope_reset(self, root: Path) -> None:
        """A cd in one fence does not carry into the next fence."""
        first = fence("bash", 'cd "$(mktemp -d)"\n' + _heredoc("gen.py"))
        second = fence("bash", _heredoc("gen.py"))
        assert tiers(first, root, "skills/x/SKILL.md") == []
        assert tiers(first + "\ntext\n\n" + second, root, "skills/x/SKILL.md") == ["critical"]


# ════════════════════════════════════════════════════════════════════════
# C — prose chmod / documentation-only prose
# ════════════════════════════════════════════════════════════════════════


class TestProseChmod:
    @pytest.mark.parametrize(
        ("rel", "line"),
        [
            # amama design/archived TRDD, inline code in a sentence (census)
            (
                "design/archived/TRDD-20260717-YQTG2RWK-x.md",
                "2. **3 scripts not executable** → `" + _CX + "amama_state_paths.py\n",
            ),
            # llm-externalizer CHANGELOG.md list item (census)
            ("CHANGELOG.md", "  * " + _CX + "scripts/check_references.py\n"),
            ("skills/x/SKILL.md", "Then `" + _CX + "scripts/run.py` once.\n"),
            ("agents/a.md", "Make it runnable: " + _CX + "hooks/pre.sh\n"),
        ],
    )
    def test_prose_chmod_is_silent(self, root: Path, rel: str, line: str) -> None:
        assert tiers(line, root, rel) == []

    @pytest.mark.parametrize("rel", ["skills/x/SKILL.md", "README.md", "docs/dev.md"])
    def test_chmod_in_a_bash_fence_fires_on_any_markdown(self, root: Path, rel: str) -> None:
        assert tiers(fence("bash", _CX + "scripts/x.py\n"), root, rel) == ["critical"]

    def test_doc_only_prose_redirect_is_silent(self, root: Path) -> None:
        line = "- fixed: echo x " + _GT + " $CLAUDE_PLUGIN_ROOT/hooks/x.sh\n"
        assert tiers(line, root, "CHANGELOG.md") == []

    def test_same_prose_redirect_on_an_instruction_surface_fires(self, root: Path) -> None:
        line = "- now run: echo x " + _GT + " $CLAUDE_PLUGIN_ROOT/hooks/x.sh\n"
        assert tiers(line, root, "skills/x/SKILL.md") == ["critical"]


# ════════════════════════════════════════════════════════════════════════
# D — positional parameters, `$0`, unquoted `$( … )`
# ════════════════════════════════════════════════════════════════════════


class TestPositionalAndSpecialParams:
    @pytest.mark.parametrize(
        "dst",
        [
            '"$1/review-$(date +%Y-%m-%d).md"',  # eins78 test-commit-gate.sh (census)
            '"$1/gen.sh"',
            '"${10}/gen.sh"',
            '"$@"',
            "$*/gen.sh",
            "$2",
        ],
    )
    def test_positional_destination_is_silent(self, root: Path, dst: str) -> None:
        src = "#!/bin/sh\nprintf x \\\n    " + _GT + " " + dst + "\n"
        assert tiers(src, root, "scripts/t.sh") == []

    def test_positional_tail_under_an_in_plugin_prefix_is_t2(self, root: Path) -> None:
        src = "#!/bin/sh\necho x " + _GT + ' "$CLAUDE_PLUGIN_DATA/$1"\n'
        assert tiers(src, root, "scripts/t.sh") == ["major"]

    def test_anchored_script_destination_still_fires(self, root: Path) -> None:
        src = "#!/bin/sh\necho x " + _GT + ' "$CLAUDE_PLUGIN_ROOT/gen.sh"\n'
        assert tiers(src, root, "scripts/t.sh") == ["critical"]

    def test_dollar_zero_in_a_non_shell_file_is_not_the_file(self, root: Path) -> None:
        """llm-externalizer security_scan.test.ts:690 — a JS comment (census)."""
        line = "    // small content cost " + _GT + " $0 so a budget of 0 refuses.\n"
        assert tiers(line, root, "src/security_scan.test.ts") == []

    def test_dollar_zero_in_a_shell_script_is_a_self_rewrite(self, root: Path) -> None:
        assert tiers("#!/bin/sh\necho x " + _GT + ' "$0"\n', root, "scripts/t.sh") == ["critical"]

    def test_extensionless_shell_script_still_folds_dollar_zero(self, root: Path) -> None:
        assert tiers("#!/bin/bash\necho x " + _GT + ' "$0"\n', root, "hooks/run") == ["critical"]

    def test_unquoted_cmdsub_middle_with_literal_non_script_name(self, root: Path) -> None:
        """eins78 private-podcast-feed/README.md bash fence (census)."""
        body = "pnpm tsx generate-feed.ts " + _GT + " public/p/$(cat .token)/feed.xml\n"
        assert tiers(fence("bash", body), root, "skills/p/README.md") == []

    def test_unquoted_cmdsub_middle_with_a_script_name_is_t2(self, root: Path) -> None:
        src = "#!/bin/sh\necho x " + _GT + " $CLAUDE_PLUGIN_DATA/$(date +%s)/gen.sh\n"
        assert tiers(src, root, "scripts/t.sh") == ["major"]


class TestJsonLinesIsData:
    def test_jsonl_record_is_silent(self, root: Path) -> None:
        rec = '{"id": "x", "content": "Exec: ' + _CX + 'evil.sh && ./evil.sh"}\n'
        assert tiers(rec, root, "tests/bench/corpus.jsonl") == []

    def test_same_text_in_a_shell_script_fires(self, root: Path) -> None:
        assert tiers("#!/bin/sh\n" + _CX + "evil.sh\n", root, "scripts/t.sh") == ["critical"]


# ════════════════════════════════════════════════════════════════════════
# F1 — generate-then-chmod of a NEW extensionless file
# ════════════════════════════════════════════════════════════════════════


class TestGenerateThenChmodExtensionless:
    @pytest.mark.parametrize(
        ("write", "chmod_line"),
        [
            ("cat " + _GT + " hook <<EOF\n#!/bin/sh\necho hi\nEOF\n", 6),
            ("printf '#!/bin/sh\\necho hi\\n' " + _GT + " hook\n", 3),
            ("echo 'echo hi' " + _GT + _GT + " hook\n", 3),
        ],
    )
    @pytest.mark.parametrize("where", ["sh", "fence"])
    def test_fires(self, root: Path, write: str, chmod_line: int, where: str) -> None:
        body = write + _CX + "hook\n./hook\n"
        if where == "sh":
            found = guard.inplugin_script_write_findings("#!/bin/sh\n" + body, "hooks/gen.sh", root)
            lines = {f.line_no for f in found if f.tier == "critical"}
            assert chmod_line in lines
        else:
            assert "critical" in tiers(fence("bash", body), root, "skills/x/SKILL.md")

    def test_heredoc_opener_line_itself_fires_in_sh(self, root: Path) -> None:
        src = "#!/bin/sh\ncat " + _GT + " hook <<EOF\n#!/bin/sh\necho hi\nEOF\n" + _CX + "hook\n"
        found = guard.inplugin_script_write_findings(src, "hooks/gen.sh", root)
        assert (2, "critical") in {(f.line_no, f.tier) for f in found}

    def test_out_of_tree_generate_then_chmod_is_silent(self, root: Path) -> None:
        src = "#!/bin/sh\nprintf x " + _GT + " /tmp/hook\n" + _CX + "/tmp/hook\n"
        assert tiers(src, root, "hooks/gen.sh") == []

    def test_chmod_of_a_never_written_bare_word_stays_silent(self, root: Path) -> None:
        assert tiers("#!/bin/sh\n" + _CX + "hook\n", root, "hooks/gen.sh") == []


# ════════════════════════════════════════════════════════════════════════
# F2 — unplaceable os.chmod argument → T3 INFO
# ════════════════════════════════════════════════════════════════════════

_OSCH = "os." + _CHMOD


class TestOsChmodUnplaceableIsT3:
    @pytest.mark.parametrize(
        "arg", ["sys.argv[1]", "build_path()", "dest", "os.path.join(base, name)", "ROOT + '/x.py'"]
    )
    @pytest.mark.parametrize("rel", ["doc.md", "broken.py"])
    def test_is_info_only(self, root: Path, arg: str, rel: str) -> None:
        call = _OSCH + "(" + arg + ", 0o755)\n"
        src = fence("python", call) if rel.endswith(".md") else call + "x = (\n"
        assert tiers(src, root, rel) == ["info"]

    def test_parseable_python_is_info_via_the_ast_path(self, root: Path) -> None:
        src = "import os, sys\n" + _OSCH + "(sys.argv[1], 0o755)\n"
        assert tiers(src, root, "scripts/p.py") == ["info"]

    def test_literal_in_plugin_target_still_critical(self, root: Path) -> None:
        call = _OSCH + '("$CLAUDE_PLUGIN_ROOT/hook.py", 0o755)\n'
        assert tiers(fence("python", call), root, "doc.md") == ["critical"]

    def test_name_bound_to_in_plugin_literal_still_critical(self, root: Path) -> None:
        body = 'dest = "$CLAUDE_PLUGIN_DATA/hook.py"\n' + _OSCH + "(dest, 0o755)\n"
        assert tiers(fence("python", body), root, "doc.md") == ["critical"]

    def test_t3_is_non_blocking_at_the_emitter(self, root: Path) -> None:
        (root / "scripts" / "broken.py").write_text(_OSCH + "(sys.argv[1], 0o755)\nx = (\n")
        report = ValidationReport()
        vsec.check_phase2e_extras(root, report)
        rows = [r for r in report.results if r.message.startswith("RC-164")]
        assert rows and {r.level for r in rows} == {"INFO"}


# ════════════════════════════════════════════════════════════════════════
# G — issue 317: a whole-line `//` comment in a JS / TS source
# ════════════════════════════════════════════════════════════════════════

# A redirect into an in-plugin script (fires critical wherever it is code).
_WR = "echo x " + _GT + " $CLAUDE_PLUGIN_ROOT/hooks/x.sh"
_HD = "cat " + _GT + " hooks/a.sh <<EOF"
_BT = chr(96)  # a backtick, built so the source holds no literal one
_HTML_OPEN = "<" + "!--"  # JS Annex B `<!--` line-comment opener
_HTML_CLOSE = "--" + ">"  # JS Annex B `-->` line-leading closer


def _crit_lines(content: str, plugin_root: Path, rel: str) -> list[int]:
    found = guard.inplugin_script_write_findings(content, rel, plugin_root)
    return sorted(f.line_no for f in found if f.tier == "critical")


class TestJsLineCommentIsNotAWrite:
    """A line that is lexically a `//` comment is not a program; every `//`
    that is NOT a line comment (string, URL, template text, block comment,
    shell file) keeps firing. The code rows use `_HD` (a heredoc opener in a
    string): a redirect whose destination token runs into the closing `");`
    is silent on HEAD 5a2dbf51 already, a separate false negative."""

    @pytest.mark.parametrize(
        ("rel", "src"),
        [
            # the issue 317 shape: a comment describing what the parser handles
            ("hooks/x.ts", "// " + _HD + " is parsed by handleHeredoc\n"),
            ("hooks/x.ts", "    // " + _WR + "\n"),
            ("hooks/x.js", "//\t" + _WR + "\n"),
            ("hooks/x.mjs", "// " + _WR + "\n"),
            ("hooks/x.cjs", "// " + _WR + "\n"),
            # a closed block comment and a closed template before the comment
            ("hooks/x.ts", "/* header */\nconst t = `a ${b} c`;\n// " + _WR + "\n"),
            ("hooks/x.ts", "#!/usr/bin/env node\n// " + _WR + "\n"),
        ],
    )
    def test_line_comment_is_silent(self, root: Path, rel: str, src: str) -> None:
        # Tranche 2 (A01-A03 option (b)): the skip stays non-blocking but is
        # stated by ONE info row per file, never silent.
        assert tiers(src, root, rel) == ["info"]

    def test_real_write_in_the_same_file_still_fires(self, root: Path) -> None:
        src = "// note: " + _WR + '\nrun("' + _HD + '");\n'
        assert _crit_lines(src, root, "hooks/x.ts") == [2]

    @pytest.mark.parametrize(
        ("rel", "src"),
        [
            # the same text as CODE
            ("hooks/x.ts", 'run("' + _HD + '");\n'),
            # a path in a string after code on the same line
            ("hooks/x.ts", 'const a = 1; run("' + _HD + '"); // note\n'),
            # `//` inside a string literal / URL before the write
            ("hooks/x.ts", 'fetch("https://x/.claude/y"); run("' + _HD + '");\n'),
            # a line that starts with a string holding `//`
            ("hooks/x.ts", 'const a = [\n  "// ' + _HD + '",\n];\n'),
            # template literal text spanning lines
            ("hooks/x.ts", "const s = `\n// " + _WR + "\n`;\nrun(s);\n"),
            ("hooks/x.ts", "const s = `${f(`x`)} {\n// " + _WR + "\n`;\n"),
            # a string continued by a trailing backslash
            ("hooks/x.ts", 'const s = "start \\\n// ' + _HD + '";\n'),
            # a block comment that hides code after it
            ("hooks/x.ts", '/* note */ run("' + _HD + '");\n'),
            ("hooks/x.ts", '/*\n// still inside */ run("' + _HD + '");\n'),
            # fail closed: after a lone `/` followed by a backtick the lexer
            # cannot tell regex from division, so no later line is skipped
            ("hooks/x.ts", "const r = a / b + `\n// " + _WR + "\n`;\n"),
            ("hooks/x.ts", "const r = /`/;\n// " + _WR + "\n"),
            # not a comment in a shell file, nor in a shell-shebang JS file
            ("hooks/x.sh", "#!/bin/sh\n// " + _HD + "\n"),
            ("hooks/x.js", "#!/bin/sh\n// ; " + _WR + "\n"),
            # `//bin/echo` is a command path, never `// ` comment text
            ("hooks/x.js", "//bin/" + _WR + "\n"),
            # a shebang whose interpreter is a shell, though it names node
            ("hooks/x.js", "#!/usr/bin/env -S node=1 sh\n// ; " + _WR + "\n"),
            # JS line terminators other than LF end a `//` comment: the code
            # after them runs, so the lexer fails closed on them
            ("hooks/x.ts", "// x\N{LINE SEPARATOR}run(\x22" + _HD + "\x22);\n"),
            ("hooks/x.ts", "// x\N{PARAGRAPH SEPARATOR}run(\x22" + _HD + "\x22);\n"),
            ("hooks/x.ts", "// x\rrun(\x22" + _HD + "\x22);\n"),
            # a quoted backtick inside `${ }` does not close the template
            ("hooks/x.ts", "const s = `${\x22`\x22} {\n// " + _WR + "\n`;\n"),
            # JSX children are text, not comments: .tsx / .jsx are not skipped
            ("hooks/x.tsx", "// " + _WR + "\n"),
            ("hooks/x.jsx", "// " + _WR + "\n"),
        ],
    )
    def test_non_comment_slashes_still_fire(self, root: Path, rel: str, src: str) -> None:
        assert "critical" in tiers(src, root, rel)

    @pytest.mark.parametrize(
        ("rel", "src", "target"),
        [
            # Annex B HTML-like comments (sloppy-mode .js / .cjs): `<!--` and a
            # line-leading `-->` open a line comment, so the lexer misreads a
            # later quote or backtick and would skip a `//` line that node runs
            # inside a real template or string. Probes C01-C04 of the G5 verify.
            ("hooks/x.cjs", _HTML_OPEN + " " + _BT + "\nconst s = " + _BT + "\n// ; " + _WR + "\n" + _BT + ";\n", 3),
            ("hooks/x.js", _HTML_OPEN + " " + _BT + "\nconst s = " + _BT + "\n// ; " + _WR + "\n" + _BT + ";\n", 3),
            ("hooks/x.cjs", _HTML_OPEN + ' " \\\nconst s = "a \\\n// ; ' + _WR + '";\n', 3),
            ("hooks/x.cjs", "x = 1\n" + _HTML_CLOSE + " " + _BT + "\nconst s = " + _BT + "\n// ; " + _WR + "\n" + _BT + ";\n", 4),
            # `-->` right after a block comment that closes on its own line
            ("hooks/x.cjs", "/*\n x */ " + _HTML_CLOSE + " " + _BT + "\nconst s = " + _BT + "\n// ; " + _WR + "\n" + _BT + ";\n", 4),
            # `<!--` after a lone `/` (division or regex): the file has a marker
            ("hooks/x.cjs", "a = b / c " + _HTML_OPEN + " x\n// ; " + _WR + "\n", 2),
        ],
    )
    def test_html_comment_marker_fails_closed(self, root: Path, rel: str, src: str, target: int) -> None:
        assert target in _crit_lines(src, root, rel)

    @pytest.mark.parametrize(
        "src",
        [
            # near misses: `-->` not at the line start, `<!` without the dashes
            "while (n --> 0) {}\n// " + _WR + "\n",
            "const a = 1; // <! not a marker\n// " + _WR + "\n",
        ],
    )
    def test_ordinary_comment_without_a_marker_is_still_skipped(self, root: Path, src: str) -> None:
        # Tranche 2 (A01-A03 option (b)): the skip stays non-blocking but is
        # stated by ONE info row per file, never silent.
        assert tiers(src, root, "hooks/x.cjs") == ["info"]


# ════════════════════════════════════════════════════════════════════════
# G5 holds A27, A28, A04 (lane-b holds section 5): STRICTER only. Each one
# removes `//` skips and never adds one, so no attack can start to pass.
# ════════════════════════════════════════════════════════════════════════

_BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"  # U+FEFF, named so the source holds no raw BOM
_LT = "<"  # JSX tags are built from _LT / _GT like every other needle here


class TestJsLexerStricterHolds:
    """A27: whitespace or a BOM before `#!` defeats every shebang (kernel,
    node, shell), so the file can only run through a shell fallback or an
    explicit interpreter: no line of it is skipped. A28: a non-ASCII space
    before or after `//` is not treated as comment text (stricter). A04: Bun
    parses JSX in `.js`, where a `//` line inside an element is TEXT, so a
    JSX-tag shape in code (whitespace after `<` allowed) or a lexer stop
    fails the whole file closed."""

    def test_bom_before_shell_shebang_fails_closed(self, root: Path) -> None:
        src = _BOM + "#!/bin/sh\n// ; " + _WR + "\n"
        assert 2 in _crit_lines(src, root, "hooks/x.js")

    def test_bom_before_node_shebang_fails_closed(self, root: Path) -> None:
        src = _BOM + "#!/usr/bin/env node\n// ; " + _WR + "\n"
        assert 2 in _crit_lines(src, root, "hooks/x.js")

    @pytest.mark.parametrize(
        "space",
        [
            "\N{NO-BREAK SPACE}",
            "\N{EM SPACE}",
            "\N{IDEOGRAPHIC SPACE}",
            "\N{INFORMATION SEPARATOR FOUR}",
        ],
        ids=["U+00A0", "U+2003", "U+3000", "U+001C"],
    )
    def test_unicode_space_after_slashes_is_not_a_comment_skip(self, root: Path, space: str) -> None:
        src = "//" + space + _WR + "\n"
        assert 1 in _crit_lines(src, root, "hooks/x.js")

    @pytest.mark.parametrize(
        ("src", "target"),
        [
            # element text: `<x>` opens an element, the `//` line is text in it
            ("const e = " + _LT + "x" + _GT + "\n// ; " + _WR + "\n" + _LT + "/x" + _GT + ";\n", 2),
            # a fragment `<>` alone
            ("const e = " + _LT + _GT + "\n// ; " + _WR + "\n", 2),
            # a closing `</` alone, AFTER the `//` line: the whole file fails closed
            ("// ; " + _WR + "\nconst e = " + _LT + "/x" + _GT + ";\n", 1),
            # a tag after a lone `/` (division or regex) on the same line
            ("x = a / 2; e = " + _LT + "x" + _GT + "\n// ; " + _WR + "\n", 2),
            # JSX names may start with `_` or `$` as well as a letter
            ("const e = " + _LT + "_x" + _GT + "\n// ; " + _WR + "\n", 2),
            ("const e = " + _LT + "$x" + _GT + "\n// ; " + _WR + "\n", 2),
        ],
    )
    def test_jsx_tag_shape_in_js_fails_closed(self, root: Path, src: str, target: int) -> None:
        assert target in _crit_lines(src, root, "hooks/x.js")

    @pytest.mark.parametrize(
        ("src", "target"),
        [
            # A04 finding 1: JSX allows whitespace between `<` and the name,
            # `/` or `>` (Bun jsx loader), so `< x>` and `< /x>` are tags too
            ("const e = " + _LT + " x" + _GT + "\n// ; " + _WR + "\n" + _LT + " /x" + _GT + ";\n", 2),
            # a fragment with a space inside
            ("const e = " + _LT + " " + _GT + "\n// ; " + _WR + "\n", 2),
            # a tab after `<`
            ("const e = " + _LT + "\tx" + _GT + "\n// ; " + _WR + "\n" + _LT + "\t/x" + _GT + ";\n", 2),
            # `<` ends the line and the name sits on the next one (both tags)
            ("const e = " + _LT + "\nx" + _GT + "\n// ; " + _WR + "\n" + _LT + "\n/x" + _GT + ";\n", 3),
            # the same, every `<` in the rest after a lone `/` (division or regex)
            ("a = b / 2 " + _LT + "\nx" + _GT + "\n// ; " + _WR + "\nc = d / 2 " + _LT + "\n/x" + _GT + ";\n", 3),
            # comment trivia between `<` and the name: the `/` of `//` or `/*`
            # after optional whitespace is in the shape class, so both fail closed
            ("const e = " + _LT + " // c\nx" + _GT + "\n// ; " + _WR + "\n", 3),
            ("const e = " + _LT + " /* c */ x" + _GT + "\n// ; " + _WR + "\n", 2),
        ],
    )
    def test_jsx_tag_with_whitespace_after_lt_fails_closed(self, root: Path, src: str, target: int) -> None:
        assert target in _crit_lines(src, root, "hooks/x.js")

    @pytest.mark.parametrize(
        ("src", "target"),
        [
            # Tranche 2 (Part 1): U+FEFF is ECMAScript WhiteSpace, so JSX allows
            # it between `<` and the name, `/` or `>` just like a space; Python
            # `\s` and `str.rstrip()` do not treat it as whitespace, so each of
            # these escaped the A04 checks before the fix.
            ("const e = " + _LT + _BOM + "x" + _GT + "\n// ; " + _WR + "\n" + _LT + _BOM + "/x" + _GT + ";\n", 2),
            # BOM then a space, a space then BOM, before the name
            ("const e = " + _LT + _BOM + " x" + _GT + "\n// ; " + _WR + "\n", 2),
            ("const e = " + _LT + " " + _BOM + "x" + _GT + "\n// ; " + _WR + "\n", 2),
            # a closing tag with a BOM after `<`, AFTER the `//` line
            ("// ; " + _WR + "\nconst e = " + _LT + _BOM + "/x" + _GT + ";\n", 1),
            # a fragment `<` BOM `>`
            ("const e = " + _LT + _BOM + _GT + "\n// ; " + _WR + "\n", 2),
            # `<` then a BOM at the line end: the name sits on the next line
            ("const e = " + _LT + _BOM + "\nx" + _GT + "\n// ; " + _WR + "\n", 3),
            # the same with a mixed space / BOM tail
            ("const e = " + _LT + " " + _BOM + " \nx" + _GT + "\n// ; " + _WR + "\n", 3),
            # the same in the rest after a lone `/` (division or regex)
            ("a = b / 2 " + _LT + _BOM + "\nx" + _GT + "\n// ; " + _WR + "\n", 3),
            ("a = b / 2 " + _LT + _BOM + " " + _BOM + "\nx" + _GT + "\n// ; " + _WR + "\n", 3),
        ],
        ids=["bom-tag", "bom-space", "space-bom", "bom-close-after", "bom-fragment", "bom-eol", "mixed-eol", "slash-bom-eol", "slash-mixed-eol"],
    )
    def test_bom_after_lt_fails_closed_in_js(self, root: Path, src: str, target: int) -> None:
        assert target in _crit_lines(src, root, "hooks/x.js")

    def test_comparison_with_an_identifier_fails_closed_in_js(self, root: Path) -> None:
        """Cost accepted (security first): `a < b` has the shape of a JSX tag
        with whitespace after `<`, so a .js file holding it skips no line."""
        src = "const a = 1;\n// benign comment: " + _WR + "\nif (a " + _LT + " b) {}\n"
        assert 2 in _crit_lines(src, root, "hooks/x.js")

    def test_stop_line_after_a_whitespace_tag_fails_closed(self, root: Path) -> None:
        """A04 finding 4: a lexer stop (here a lone `/` before a backtick) must
        not keep the skips gathered before it in a .js file."""
        head = "const e = " + _LT + " x" + _GT + "\n// ; " + _WR + "\n"
        src = head + "a/" + _BT + "\n" + _BT + "\n" + _LT + "/x" + _GT + ";\n"
        assert 2 in _crit_lines(src, root, "hooks/x.js")

    @pytest.mark.parametrize(
        ("rel", "expected"),
        [
            # .js: Bun parses JSX there, so a stop drops every skip
            ("hooks/x.js", frozenset()),
            # .mjs / .cjs / .ts keep the skips gathered before the stop
            ("hooks/x.mjs", frozenset({0})),
            ("hooks/x.cjs", frozenset({0})),
            ("hooks/x.ts", frozenset({0})),
        ],
    )
    @pytest.mark.parametrize(
        "stop_line",
        [
            "a / b + " + _BT,
            "a / b /* c",
            "x = 1\N{LINE SEPARATOR}y = 2",
        ],
        ids=["slash-backtick", "slash-block", "line-separator"],
    )
    def test_early_stop_drops_every_skip_only_in_js(self, rel: str, expected: frozenset[int], stop_line: str) -> None:
        assert guard._js_line_comment_lines(["// note", stop_line, "// later"], rel) == expected

    @pytest.mark.parametrize(
        "line1",
        [
            " " + _BOM + "#!/bin/sh",
            _BOM + " #!/bin/sh",
            "\t#!/usr/bin/env node",
        ],
        ids=["space-bom", "bom-space", "tab"],
    )
    def test_junk_before_shebang_fails_closed(self, root: Path, line1: str) -> None:
        """A27 finding 2b: any mix of whitespace and U+FEFF before `#!` means
        line 1 is not a shebang at byte 0, so no line of the file is skipped."""
        src = line1 + "\n// ; " + _WR + "\n"
        assert 2 in _crit_lines(src, root, "hooks/x.js")

    @pytest.mark.parametrize(
        "src",
        [
            "// plain first line\n// " + _WR + "\n",
            _BOM + "const a = 1;\n// " + _WR + "\n",
        ],
        ids=["plain-comment", "bom-without-shebang"],
    )
    def test_first_line_without_shebang_keeps_skips(self, root: Path, src: str) -> None:
        # Tranche 2 (A01-A03 option (b)): the skip stays non-blocking but is
        # stated by ONE info row per file, never silent.
        assert tiers(src, root, "hooks/x.js") == ["info"]

    @pytest.mark.parametrize(
        "space",
        ["\N{NO-BREAK SPACE}", "\N{INFORMATION SEPARATOR FOUR}"],
        ids=["U+00A0", "U+001C"],
    )
    def test_unicode_space_before_slashes_is_not_a_comment_skip(self, root: Path, space: str) -> None:
        """A28 finding 3: only ASCII space or tab is indentation; a line
        starting with another space is lexed as code."""
        src = space + "// ; " + _WR + "\n"
        assert 1 in _crit_lines(src, root, "hooks/x.js")

    @pytest.mark.parametrize("indent", ["  ", "\t"], ids=["spaces", "tab"])
    def test_ascii_indentation_before_slashes_still_skips(self, root: Path, indent: str) -> None:
        # Tranche 2 (A01-A03 option (b)): the skip stays non-blocking but is
        # stated by ONE info row per file, never silent.
        assert tiers(indent + "// " + _WR + "\n", root, "hooks/x.js") == ["info"]

    def test_plain_js_comment_without_a_jsx_shape_is_still_skipped(self, root: Path) -> None:
        """Control: the issue 317 FP fix survives in a .js file with no JSX shape
        (a `<` followed by optional whitespace then a digit is a comparison)."""
        src = "const a = 1;\n// benign comment: " + _WR + "\nif (a " + _LT + " 2) {}\n"
        # Tranche 2 (A01-A03 option (b)): the skip stays non-blocking but is
        # stated by ONE info row per file, never silent.
        assert tiers(src, root, "hooks/x.js") == ["info"]


# ════════════════════════════════════════════════════════════════════════
# Tranche 2 — lane-b holds A01-A03, option (b): a skipped `//` line that would
# otherwise be critical is STATED by ONE non-blocking info row per file.
# ════════════════════════════════════════════════════════════════════════


class TestJsCommentSkipIsStated:
    def test_one_info_row_per_file_for_write_shaped_skips(self, root: Path) -> None:
        src = "// " + _WR + "\nconst a = 1;\n    // ; " + _WR + "\n"
        found = guard.inplugin_script_write_findings(src, "hooks/x.ts", root)
        assert [f.tier for f in found] == ["info"]
        assert found[0].line_no == 1
        assert "2 whole-line // comment line(s)" in found[0].message
        assert "line(s) 1, 3." in found[0].message
        assert "run through sh" in found[0].message

    @pytest.mark.parametrize(
        "src",
        [
            "// just a note\nconst a = 1;\n",
            # a write, but not into the plugin tree: never critical, so no row
            "// echo x " + _GT + " /tmp/out.txt\n",
        ],
        ids=["no-write", "out-of-tree-write"],
    )
    def test_no_info_row_when_no_skipped_line_would_be_critical(self, root: Path, src: str) -> None:
        assert tiers(src, root, "hooks/x.js") == []

    def test_attack_side_findings_are_unchanged(self, root: Path) -> None:
        """The real write keeps its critical row; the info row is added beside it
        and lists ONLY the skipped line (the code line 2 is not in it)."""
        src = "// note: " + _WR + "\nrun(\x22" + _HD + "\x22);\n"
        assert _crit_lines(src, root, "hooks/x.ts") == [2]
        assert sorted(tiers(src, root, "hooks/x.ts")) == ["critical", "info"]
        found = guard.inplugin_script_write_findings(src, "hooks/x.ts", root)
        info = [f for f in found if f.tier == "info"]
        assert "1 whole-line // comment line(s)" in info[0].message
        assert "line(s) 1." in info[0].message

    @pytest.mark.parametrize(
        "src",
        [
            "#!/bin/sh\n// ; " + _WR + "\n",
            "const e = " + _LT + _BOM + "x" + _GT + "\n// ; " + _WR + "\n",
        ],
        ids=["shell-shebang", "bom-jsx"],
    )
    def test_fail_closed_file_has_no_info_row(self, root: Path, src: str) -> None:
        """Nothing was skipped, so the line is a critical finding and no info row is added."""
        assert tiers(src, root, "hooks/x.js") == ["critical"]

    def test_info_row_is_non_blocking_at_the_emitter(self, root: Path) -> None:
        (root / "hooks").mkdir()
        (root / "hooks" / "x.ts").write_text("// " + _WR + "\n// ; " + _WR + "\n")
        report = ValidationReport()
        vsec.check_phase2e_extras(root, report)
        rows = [r for r in report.results if r.message.startswith("RC-164")]
        assert len(rows) == 1
        assert rows[0].level == "INFO"
