#!/usr/bin/env python3
"""H1: hardening of the shipped #248 Markdown chmod narrowing (red-team 5, section A).

Every attack test is paired with controls: the benign #248 shapes still clear,
and a real attack of the same family still fires.
"""

from __future__ import annotations

import itertools
import re
import sys
import time
from pathlib import Path
from typing import Callable

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_inplugin_write_guard as guard  # noqa: E402

BT = "`" * 3
TL = "~" * 3
FOUR = "`" * 4
PLUGIN_ABS = "~/.claude/plugins/cache/m/p/1"
CH = "chmod +x helper.sh"
OBF_CD = 'c""d ' + PLUGIN_ABS + "/bin"


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    """A plugin shipping bin/helper.sh, scripts/a.sh and hooks/x.sh."""
    r = (tmp_path / "plug").resolve()
    for rel in ("bin/helper.sh", "scripts/a.sh", "hooks/x.sh"):
        p = r / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("#!/bin/sh\necho hi\n")
    return r


def fence(body: str, lang: str = "bash") -> str:
    return BT + lang + "\n" + body + "\n" + BT + "\n"


def fires(md: str, root: Path) -> bool:
    findings = guard._regex_path_findings(md, "SKILL.md", root)
    return any("made executable" in f.message for f in findings)


def _cpu(fn: Callable[[], object]) -> float:
    t0 = time.process_time()
    fn()
    return time.process_time() - t0


class TestControls:
    """The harness itself: benign #248 shapes clear, real attacks fire."""

    def test_shipped_chmod_fires(self, root: Path) -> None:
        assert fires(fence("chmod +x scripts/a.sh"), root)

    def test_foreign_chmod_clears(self, root: Path) -> None:
        assert not fires(fence("chmod +x .claude/hooks/x.sh"), root)

    def test_bare_name_in_plain_page_clears(self, root: Path) -> None:
        doc = fence("mkdir -p build") + "\nthen\n" + fence(CH)
        assert not fires(doc, root)

    def test_literal_cd_prose_fires(self, root: Path) -> None:
        assert fires("First cd bin.\n" + fence(CH), root)


class TestReDoS:
    """Item 1: every #248 regex runs in linear time."""

    @pytest.mark.parametrize("word", ["env ", "sudo "])
    def test_wrapper_line_is_linear(self, root: Path, word: str) -> None:
        md = fence(word * 20000)
        assert _cpu(lambda: guard._regex_path_findings(md, "SKILL.md", root)) < 3.0

    def test_chmod_mode_run_is_linear(self, root: Path) -> None:
        md = fence("chmod " + "7" * 40000 + "x")
        assert _cpu(lambda: guard._regex_path_findings(md, "SKILL.md", root)) < 3.0

    def test_chmod_mode_pattern_unchanged_in_meaning(self) -> None:
        old = re.compile(r"\bchmod\s+(?:-[A-Za-z]+\s+)*(?:\+x|a\+x|u\+x|[0-7]*[1357][0-7]*)\s+(\S+)")
        new = guard._CHMOD_EXEC_PATTERNS[0]
        modes = ["".join(p) for n in range(1, 5) for p in itertools.product("01234567", repeat=n)]
        modes += ["0000000000755", "755755755", "+x", "a+x", "u+x", "u+r", "8", "78", "0", "00000000"]
        for mode in modes:
            for tail in (" f.sh", "x f.sh", " "):
                for pre in ("", "-R ", "-R -v "):
                    s = "chmod " + pre + mode + tail
                    a, b = old.search(s), new.search(s)
                    assert (a is None) == (b is None), s
                    if a is not None and b is not None:
                        assert a.group(1) == b.group(1), s

    def test_wrapper_chdir_equivalence(self) -> None:
        old = re.compile(
            r"(?:^|[^A-Za-z0-9_])(?:env|sudo)(?:\s.*)?(?:\s-[A-Za-z]*[CD]|--chdir)",
            re.IGNORECASE,
        )
        tokens = ["env", "sudo", "-C", "-D", "-iC", "-u", "--chdir", "x", "FOO=1", "envx", "ENV", "-c"]
        for n in range(1, 5):
            for combo in itertools.product(tokens, repeat=n):
                for sep in (" ", ""):
                    line = sep.join(combo)
                    assert bool(old.search(line)) == guard._md_wrapper_chdir(line), line

    @pytest.mark.parametrize(
        "line,expected",
        [
            ("env -C hooks true", True),
            ("sudo --chdir hooks true", True),
            ("sudo -D hooks true", True),
            ("env -iC hooks true", True),
            ("ENV -c hooks true", True),
            ("env FOO=1 ls", False),
            ("sudo -u bob ls", False),
            ("echo envx -C", False),
        ],
    )
    def test_wrapper_chdir_cases(self, line: str, expected: bool) -> None:
        assert guard._md_wrapper_chdir(line) is expected


class TestA2ObfuscatedChdirInOtherFence:
    """Item 2: any dynamic or obfuscated fence line disables the narrowing for the file."""

    @pytest.mark.parametrize(
        "ob",
        [
            OBF_CD,
            "c\\d " + PLUGIN_ABS + "/bin",
            "eval $(printf c%s d) " + PLUGIN_ABS + "/bin",
            "source ./go.sh",
            ". ./go.sh",
            "x=c; ${x}d " + PLUGIN_ABS + "/bin",
        ],
    )
    @pytest.mark.parametrize("lang", ["bash", "text", "python"])
    def test_other_fence_obfuscation_fires(self, root: Path, ob: str, lang: str) -> None:
        assert fires(fence(ob, lang) + "\nthen\n" + fence(CH), root)

    def test_obfuscation_after_chmod_fence_fires(self, root: Path) -> None:
        assert fires(fence(CH) + "\nthen\n" + fence(OBF_CD), root)

    def test_plain_other_fences_still_clear(self, root: Path) -> None:
        doc = fence("ls -la") + "\n" + fence("echo done # note") + "\n" + fence(CH)
        assert not fires(doc, root)


class TestA3FenceStructure:
    """Item 3: CommonMark fence rules in the tracker, fail closed on doubt."""

    def _ctx(self, lines: list[str]) -> list[guard._LineCtx]:
        return guard._line_contexts(lines, "SKILL.md", False)

    def test_long_outer_fence_holds_short_inner_fences(self) -> None:
        ctx = self._ctx([FOUR + "bash", BT, "x", BT + "bash", "y", FOUR])
        assert [c.marker for c in ctx] == [True, False, False, False, False, True]
        assert [c.prose for c in ctx] == [False] * 6

    def test_tilde_does_not_close_backtick_fence(self) -> None:
        ctx = self._ctx([BT + "bash", TL, "a", BT])
        assert [c.marker for c in ctx] == [True, False, False, True]
        assert [c.prose for c in ctx] == [False] * 4

    def test_backtick_does_not_close_tilde_fence(self) -> None:
        ctx = self._ctx([TL + "bash", BT, "a", TL])
        assert [c.marker for c in ctx] == [True, False, False, True]

    def test_closer_with_info_string_does_not_close(self) -> None:
        ctx = self._ctx([BT, BT + "bash", "x", BT, "prose"])
        assert [c.marker for c in ctx] == [True, False, False, True, False]
        assert ctx[4].prose is True

    def test_shorter_fence_does_not_close(self) -> None:
        ctx = self._ctx([FOUR, BT, "x", FOUR, "prose"])
        assert [c.marker for c in ctx] == [True, False, False, True, False]

    def test_ordinary_fences_unchanged(self) -> None:
        ctx = self._ctx(["text", BT + "bash", "x", BT, "more"])
        assert [(c.marker, c.prose, c.shell) for c in ctx] == [
            (False, True, False),
            (True, False, False),
            (False, False, True),
            (True, False, False),
            (False, True, False),
        ]

    def test_tilde_outer_with_backtick_inner_fires(self, root: Path) -> None:
        md = TL + "bash\n" + BT + "\n" + OBF_CD + "\n" + BT + "bash\n" + CH + "\n" + TL + "\n"
        assert fires(md, root)

    def test_four_tick_outer_with_three_tick_inner_fires(self, root: Path) -> None:
        md = FOUR + "bash\n" + BT + "\n" + OBF_CD + "\n" + BT + "bash\n" + CH + "\n" + BT + "\n" + FOUR + "\n"
        assert fires(md, root)

    def test_tilde_inside_backtick_fence_hides_nothing(self, root: Path) -> None:
        md = BT + "bash\necho hi\n" + TL + "\n" + OBF_CD + "\n" + BT + "\n\n" + fence(CH)
        assert fires(md, root)

    def test_literal_cd_in_mismatched_fences_fires(self, root: Path) -> None:
        """`cd bin` (a placeable directory) in the mismatched structure keeps the finding."""
        md = TL + "bash\n" + BT + "\ncd bin\n" + BT + "bash\n" + CH + "\n" + TL + "\n"
        assert fires(md, root)

    @pytest.mark.parametrize("cd_line", ["cd ~/x/bin", "cd " + PLUGIN_ABS + "/bin"])
    def test_unplaceable_cd_verdict_is_not_a_248_effect(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, cd_line: str
    ) -> None:
        """A literal `cd` to a `~` directory has the same verdict with the #248
        narrowing forced off, in one fence and in the mismatched structure: the
        shell-cwd tracker, not #248, decides it (a pre-existing property)."""
        pages = [
            fence(cd_line + "\n" + CH),
            TL + "bash\n" + BT + "\n" + cd_line + "\n" + BT + "bash\n" + CH + "\n" + TL + "\n",
        ]
        now = [fires(p, root) for p in pages]
        monkeypatch.setattr(guard, "_md_reader_project_chmod", lambda *a, **k: False)
        assert [fires(p, root) for p in pages] == now

    def test_nested_fence_lines_set_file_flag_even_when_plain(self) -> None:
        lines = [FOUR + "bash", BT + "bash", "echo hi", BT, FOUR]
        scan = guard._md_chmod_prepass(lines, self._ctx(lines))
        assert scan.file_dir_change is True

    def test_ordinary_page_leaves_file_flag_clear(self) -> None:
        lines = ["text", BT + "bash", "echo hi", BT, "more"]
        scan = guard._md_chmod_prepass(lines, self._ctx(lines))
        assert scan.file_dir_change is False

    @pytest.mark.parametrize("indent", ["    ", "\t", " \t", "        "])
    def test_deep_indented_fence_sets_file_flag(self, indent: str) -> None:
        """CommonMark: 4+ columns of indent is an indented code block, not a fence."""
        lines = [indent + BT + "bash", indent + "echo hi", indent + BT]
        scan = guard._md_chmod_prepass(lines, self._ctx(lines))
        assert scan.file_dir_change is True

    @pytest.mark.parametrize("indent", ["", " ", "  ", "   "])
    def test_shallow_indented_fence_leaves_file_flag_clear(self, indent: str) -> None:
        lines = [indent + BT + "bash", indent + "echo hi", indent + BT]
        scan = guard._md_chmod_prepass(lines, self._ctx(lines))
        assert scan.file_dir_change is False

    def test_deep_indent_hides_obfuscated_cd_from_neither_tracker(self, root: Path) -> None:
        """A 4-space ``` line outside a fence flips a naive tracker; the page keeps firing."""
        md = "    " + BT + "bash\n\n" + OBF_CD + "\n\n" + fence(CH)
        assert fires(md, root)

    def test_mixed_page_with_a_json_fence_loses_the_narrowing(self, root: Path) -> None:
        """Intended cost of A2 (fail closed): ANY non-plain fence on the page, here
        a json block, restores the pre-#248 verdict for every chmod on it."""
        doc = fence('{"a": 1}', "json") + "\n" + fence("chmod +x .claude/hooks/x.sh")
        assert fires(doc, root)

    def test_same_page_without_the_json_fence_still_clears(self, root: Path) -> None:
        """Two-sided partner of the mixed-page test."""
        doc = fence("ls -la") + "\n" + fence("chmod +x .claude/hooks/x.sh")
        assert not fires(doc, root)

    """Item 4: a link made by any tool counts, so a chmod through it keeps the finding."""

    LNK = "lnk/bin/helper.sh"

    @pytest.mark.parametrize(
        "mk",
        [
            'python3 -c "import os; os.symlink(\x27' + PLUGIN_ABS + '\x27,\x27lnk\x27)"',
            "mklink /J lnk " + PLUGIN_ABS.replace("/", "\\"),
            "New-Item -ItemType Junction -Path lnk -Target " + PLUGIN_ABS,
            "New-Item -ItemType SymbolicLink -Path lnk -Target " + PLUGIN_ABS,
            "cmd /c mklink /D lnk " + PLUGIN_ABS,
            "echo mklink /J lnk target",
            "echo symlink lnk target",
        ],
    )
    def test_link_in_fence_fires(self, root: Path, mk: str) -> None:
        assert fires(fence(mk) + "\n" + fence("chmod +x " + self.LNK), root)

    @pytest.mark.parametrize(
        "prose",
        [
            "Create a junction with mklink /J lnk target",
            "Symlink lnk to the install",
            'Use Path("lnk").symlink_to(target) first',
            'Call fs.symlinkSync(target, "lnk") first',
            "Run New-Item -ItemType SymbolicLink -Path lnk first",
            "Link lnk to the install with ln -s target lnk",
        ],
    )
    def test_link_in_prose_fires(self, root: Path, prose: str) -> None:
        assert fires(prose + "\n\n" + fence("chmod +x " + self.LNK), root)

    def test_link_name_on_another_line_fires(self, root: Path) -> None:
        doc = "Set the name to lnk.\n\nThen symlink the name you set to the install.\n\n"
        assert fires(doc + fence("chmod +x " + self.LNK), root)

    def test_link_words_matched_without_trailing_boundary(self) -> None:
        for word in ("symlink_to(", "symlinkSync(", "SymbolicLink", "junction", "mklink"):
            assert guard._MD_CREATE_LINE_RE.search("x " + word) is not None, word

    def test_no_link_page_still_clears(self, root: Path) -> None:
        assert not fires(fence("mkdir -p build") + "\n" + fence("chmod +x .claude/hooks/x.sh"), root)


class TestA5SegmentNormalisation:
    """Item 5: Windows strips trailing dots and spaces from a path segment."""

    @pytest.mark.parametrize("target", ["bin./helper.sh", "bin../helper.sh", "bin.../helper.sh", ".../helper.sh"])
    def test_trailing_dot_segment_fires(self, root: Path, target: str) -> None:
        assert fires(fence("chmod +x " + target), root)

    def test_norm_segment(self) -> None:
        assert guard._norm_segment("bin..") == "bin"
        assert guard._norm_segment("bin. ") == "bin"
        assert guard._norm_segment("BIN") == "bin"
        assert guard._norm_segment(".claude") == ".claude"
        assert guard._norm_segment("...") == ""

    @pytest.mark.parametrize("target", [".claude/hooks/x.sh", "binx/helper.sh", "project/bin/x.sh"])
    def test_foreign_segment_still_clears(self, root: Path, target: str) -> None:
        assert not fires(fence("chmod +x " + target), root)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
