#!/usr/bin/env python3
"""Issue #305: RC-DATA-INSTALLER-001 fired when a hooks module (mod) installs deps into CLAUDE_PLUGIN_DATA.

The fix follows, as static text only (never loaded, never run), the module named by
hooks.json `modules` and the relative imports it makes, staying inside the plugin
root. It counts as an installer only when that import closure mentions
session start, CLAUDE_PLUGIN_DATA and an installer (an install command, or a quoted
package-manager command literal run by the mod, the shape of the reporter plugin).
Controls: no installer, a bare word in a comment, an absent module, an import that
leaves the plugin root, and a symlink out of the root all keep the WARNING.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-DATA-INSTALLER-001]"

INDEX = """import { registerSetup } from "./setup/register"
export const register = (on) => {
  on("session.start", async ($, e, next) => { await registerSetup($); return next(e) })
}
"""


def _plugin(tmp_path: Path, register_ts: str | None, index: str = INDEX, modules: object = None) -> Path:
    root = tmp_path / "plug"
    (root / "hooks" / "setup").mkdir(parents=True)
    (root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (root / "package.json").write_text(json.dumps({"dependencies": {"better-sqlite3": "12.0.0"}}), encoding="utf-8")
    hooks = {"modules": modules if modules is not None else ["./index.ts"]}
    (root / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    (root / "hooks" / "index.ts").write_text(index, encoding="utf-8")
    if register_ts is not None:
        (root / "hooks" / "setup" / "register.ts").write_text(register_ts, encoding="utf-8")
    return root


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.validate_gitignore(root, report)
    return [r.message for r in report.results if RULE in r.message]


NPM_CI = "export async function registerSetup($) { const d = env.CLAUDE_PLUGIN_DATA; await run(`npm ci --prefix ${d}`) }\n"
RESOLVED_NPM = (
    "export async function registerSetup($) {\n"
    "  const data = env.CLAUDE_PLUGIN_DATA\n"
    "  const npm = await firstFile($, os, dirs, \x27npm\x27)\n"
    "  await $.process.run([npm, ...steps], { cwd: data })\n"
    "}\n"
)


def test_mod_running_npm_ci_into_data_clears(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, NPM_CI)) == []


def test_mod_running_resolved_npm_into_data_clears(tmp_path: Path) -> None:
    """The reporter shape: npm resolved to a binary, run with cwd = CLAUDE_PLUGIN_DATA."""
    assert _rows(_plugin(tmp_path, RESOLVED_NPM)) == []


def test_mod_mentioning_data_without_installer_still_fires(tmp_path: Path) -> None:
    body = "export async function registerSetup($) { const d = env.CLAUDE_PLUGIN_DATA; await save(d) }\n"
    assert len(_rows(_plugin(tmp_path, body))) == 1


def test_bare_npm_word_in_comment_still_fires(tmp_path: Path) -> None:
    body = "// npm is not used here\nexport async function registerSetup($) { const d = env.CLAUDE_PLUGIN_DATA }\n"
    assert len(_rows(_plugin(tmp_path, body))) == 1


def test_imported_file_absent_still_fires(tmp_path: Path) -> None:
    assert len(_rows(_plugin(tmp_path, None))) == 1


def test_declared_module_absent_still_fires(tmp_path: Path) -> None:
    root = _plugin(tmp_path, NPM_CI, modules=["./missing.ts"])
    assert len(_rows(root)) == 1


def test_import_leaving_plugin_root_still_fires(tmp_path: Path) -> None:
    (tmp_path / "outside.ts").write_text(NPM_CI, encoding="utf-8")
    index = INDEX.replace("./setup/register", "../../outside")
    assert len(_rows(_plugin(tmp_path, None, index=index))) == 1


def test_module_path_leaving_plugin_root_still_fires(tmp_path: Path) -> None:
    (tmp_path / "outside.ts").write_text(INDEX.replace("./setup/register", "./x") + NPM_CI, encoding="utf-8")
    root = _plugin(tmp_path, None, modules=["../../outside.ts"])
    assert len(_rows(root)) == 1


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
def test_symlinked_import_out_of_root_still_fires(tmp_path: Path) -> None:
    (tmp_path / "outside.ts").write_text(NPM_CI, encoding="utf-8")
    root = _plugin(tmp_path, None)
    (root / "hooks" / "setup" / "register.ts").symlink_to(tmp_path / "outside.ts")
    assert len(_rows(root)) == 1


def test_installer_without_session_start_still_fires(tmp_path: Path) -> None:
    index = INDEX.replace("session.start", "prompt.submit")
    assert len(_rows(_plugin(tmp_path, NPM_CI, index=index))) == 1
