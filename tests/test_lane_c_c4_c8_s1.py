"""Lane C review C4, C8 and S1 (validate_plugin.py, issues #305 and #310 D).

C4: one comment line cleared RC-DATA-INSTALLER-001: `_hooks_module_installs_into_data` ran
    its substring signals over comments too (`// session.start CLAUDE_PLUGIN_DATA \x27npm\x27`).
    Comment-only lines, block comments and trailing `//` comments no longer count.
C8: the #310 D reference check was a plain substring, so `hooks/tests//runtime.sh` did not
    count as a reference to hooks/tests/runtime.sh. Path tokens are normalized too.
S1: `_hooks_module_closure_text` and `_coverage_referenced_hook_support` read a whole file
    before the size cap. They now check the size first (over the cap fails closed, as
    before), and the coverage scan skips a file whose resolved path leaves the plugin root.
Inputs: reports_dev/lane-c/review/probe_305_c2.py and probe_misc.py.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE_305 = "[RC-DATA-INSTALLER-001]"
NPM_CI = "export async function registerSetup($) { const d = env.CLAUDE_PLUGIN_DATA; await run(`npm ci --prefix ${d}`) }\n"


def _p305(tmp_path: Path, name: str, index: str) -> list[str]:
    root = tmp_path / name
    (root / "hooks").mkdir(parents=True)
    (root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (root / "package.json").write_text(json.dumps({"dependencies": {"better-sqlite3": "12.0.0"}}), encoding="utf-8")
    (root / "hooks" / "hooks.json").write_text(json.dumps({"modules": ["./index.ts"]}), encoding="utf-8")
    (root / "hooks" / "index.ts").write_text(index, encoding="utf-8")
    report = ValidationReport()
    vp.validate_gitignore(root, report)
    return [r.level for r in report.results if RULE_305 in r.message]


C4_COMMENT_ONLY = [
    ("line", "// session.start CLAUDE_PLUGIN_DATA \x27npm\x27\nexport const register = (on) => {}\n"),
    ("block", "/* session.start CLAUDE_PLUGIN_DATA \x27npm\x27 */\nexport const register = (on) => {}\n"),
    ("block_multi", "/**\n * session.start\n * CLAUDE_PLUGIN_DATA\n * \x27npm\x27\n */\nexport const register = (on) => {}\n"),
    ("hash", "# session.start CLAUDE_PLUGIN_DATA \x27npm\x27\nexport const register = (on) => {}\n"),
    ("trailing", "export const register = (on) => {} // session.start CLAUDE_PLUGIN_DATA \x27npm\x27\n"),
    ("unterminated_block", "export const register = (on) => {}\n/* session.start CLAUDE_PLUGIN_DATA \x27npm\x27\n"),
    ("control_no_installer", "export const register = (on) => {}\n"),
]


@pytest.mark.parametrize(("name", "index"), C4_COMMENT_ONLY, ids=[c[0] for c in C4_COMMENT_ONLY])
def test_c4_comment_text_does_not_count_as_installer(tmp_path: Path, name: str, index: str) -> None:
    assert _p305(tmp_path, name, index) == ["WARNING"]


def test_c4_real_installer_code_still_clears(tmp_path: Path) -> None:
    index = (
        "// sets up deps on first start; see https://example.invalid/docs\n"
        "export const register = (on) => {\n"
        "  on(\"session.start\", async ($) => { const d = env.CLAUDE_PLUGIN_DATA; await run(`npm ci --prefix ${d}`) })\n"
        "}\n"
    )
    assert _p305(tmp_path, "real", index) == []


def _d310(tmp_path: Path, name: str, cmd: str) -> list[str]:
    root = tmp_path / name
    (root / "hooks" / "tests").mkdir(parents=True)
    (root / "hooks" / "register.ts").write_text("export const register = () => {}\n", encoding="utf-8")
    (root / "hooks" / "tests" / "register.test.ts").write_text("const target = \"hooks/register.ts\"\n", encoding="utf-8")
    (root / "hooks" / "tests" / "runtime.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    hooks = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": cmd}]}]}}
    (root / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    report = ValidationReport()
    vp.check_test_coverage(root, report)
    return [r.message for r in report.results if "[RC-TEST-COVERAGE]" in r.message]


@pytest.mark.parametrize(
    "cmd",
    [
        "${CLAUDE_PLUGIN_ROOT}/hooks/tests/runtime.sh",
        "${CLAUDE_PLUGIN_ROOT}/hooks/tests//runtime.sh",
        "${CLAUDE_PLUGIN_ROOT}/hooks/tests/./runtime.sh",
        "${CLAUDE_PLUGIN_ROOT}/hooks/x/../tests/runtime.sh",
        "sh \"${CLAUDE_PLUGIN_ROOT}/hooks//tests///runtime.sh\"",
    ],
)
def test_c8_referenced_support_file_is_a_component_in_any_spelling(tmp_path: Path, cmd: str) -> None:
    rows = _d310(tmp_path, "d", cmd)
    assert len(rows) == 1 and "1 of 2" in rows[0], rows


def test_c8_unreferenced_support_file_stays_support(tmp_path: Path) -> None:
    assert _d310(tmp_path, "u", "${CLAUDE_PLUGIN_ROOT}/hooks/register.ts") == []


def test_s1_closure_checks_size_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "hooks.json").write_text(json.dumps({"modules": ["./index.ts"]}), encoding="utf-8")
    big = root / "hooks" / "index.ts"
    big.write_text("x" * 300, encoding="utf-8")
    monkeypatch.setattr(vp, "_MOD_CLOSURE_MAX_CHARS", 100)
    opened: list[str] = []
    real_open = Path.open  # ubs:ignore -- python.lifecycle.file_handle: confirmed false positive, a bound method reference, nothing is opened here

    def spy(self: Path, *a: object, **kw: object) -> object:
        opened.append(self.name)
        return real_open(self, *a, **kw)  # type: ignore[arg-type]  # ubs:ignore -- python.lifecycle.file_handle: confirmed false positive, a pass-through spy: the real handle goes to the caller, which closes it

    # Path.read_text opens through Path.open, so this sees every read of the file.
    monkeypatch.setattr(Path, "open", spy)
    assert vp._hooks_module_closure_text(root, root / "hooks" / "hooks.json") is None
    assert "index.ts" not in opened


def test_s1_closure_under_cap_still_returns_text(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "hooks.json").write_text(json.dumps({"modules": ["./index.ts"]}), encoding="utf-8")
    (root / "hooks" / "index.ts").write_text("import \"./b\"\nA\n", encoding="utf-8")
    (root / "hooks" / "b.ts").write_text("B\n", encoding="utf-8")
    text = vp._hooks_module_closure_text(root, root / "hooks" / "hooks.json")
    assert text is not None and "A" in text and "B" in text


def test_s1_coverage_checks_size_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "plug"
    hooks = root / "hooks"
    (hooks / "tests").mkdir(parents=True)
    support = hooks / "tests" / "runtime.sh"
    support.write_text("echo\n", encoding="utf-8")
    (root / "big.md").write_text("y" * 500, encoding="utf-8")
    monkeypatch.setattr(vp, "_COVERAGE_CONTENT_SCAN_CAP", 100)
    opened: list[str] = []
    real_open = Path.open  # ubs:ignore -- python.lifecycle.file_handle: confirmed false positive, a bound method reference, nothing is opened here

    def spy(self: Path, *a: object, **kw: object) -> object:
        opened.append(self.name)
        return real_open(self, *a, **kw)  # type: ignore[arg-type]  # ubs:ignore -- python.lifecycle.file_handle: confirmed false positive, a pass-through spy: the real handle goes to the caller, which closes it

    monkeypatch.setattr(Path, "open", spy)
    assert vp._coverage_referenced_hook_support(root, hooks, [support]) == {support}
    assert "big.md" not in opened


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
def test_s1_coverage_skips_symlink_out_of_root(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    hooks = root / "hooks"
    (hooks / "tests").mkdir(parents=True)
    support = hooks / "tests" / "runtime.sh"
    support.write_text("echo\n", encoding="utf-8")
    outside = tmp_path / "host.txt"
    outside.write_text("run hooks/tests/runtime.sh\n", encoding="utf-8")
    (root / "notes.md").symlink_to(outside)
    assert vp._coverage_referenced_hook_support(root, hooks, [support]) == set()
    # Control: the same reference inside the root counts.
    (root / "notes.md").unlink()
    (root / "notes.md").write_text("run hooks/tests/runtime.sh\n", encoding="utf-8")
    assert vp._coverage_referenced_hook_support(root, hooks, [support]) == {support}
