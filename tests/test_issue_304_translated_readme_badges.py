#!/usr/bin/env python3
"""Issue #304: the canon publish.py bumped the version badge in README.md only.

A plugin that ships translated READMEs (README.ja.md, README.zh-CN.md, ...) with
the same shields.io badge left every translation one release behind after each
publish. stage_update_badges must rewrite README.md AND every README.<lang>.md,
and keep the missing-badge WARNING per file. The functions are taken from the
generated publish.py (gen_publish_py), so the test runs the canon that ships.
"""

from __future__ import annotations

import ast
import importlib.util
import shutil
import tempfile
import re
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import generate_plugin_repo as gpr  # noqa: E402


class _P:
    cpv_ref_resolved = "v0.0.0"


def _stage(messages: list[str]):
    """Load the generated badge functions as a module with cprint captured; return stage_update_badges."""
    src = gpr.gen_publish_py(_P())  # type: ignore[arg-type]
    tree = ast.parse(src)
    wanted = {"_update_badge_in", "stage_update_badges"}
    segs = [
        ast.get_source_segment(src, n)
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name in wanted
    ]
    assert "stage_update_badges" in src
    # WHY a real module file and not exec: the functions are loaded through the import
    # machinery from a temp file, so the test never evaluates a string as code.
    folder = Path(tempfile.mkdtemp(prefix="cpv304-"))
    try:
        module_file = folder / "badge_funcs.py"
        module_file.write_text("\n\n".join(s for s in segs if s) + "\n", encoding="utf-8")
        spec = importlib.util.spec_from_file_location("cpv304_badge_funcs", module_file)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        for name, value in {
            "Path": Path,
            "re": re,
            "cprint": messages.append,
            "BOLD": "",
            "GREEN": "",
            "YELLOW": "",
            "NC": "",
        }.items():
            setattr(mod, name, value)
        spec.loader.exec_module(mod)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return mod.stage_update_badges


def _plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plug"
    root.mkdir()
    badge = "[![Version](https://img.shields.io/badge/version-4.0.0-blue)]"
    (root / "README.md").write_text(f"# p\n{badge}\n", encoding="utf-8")
    (root / "README.ja.md").write_text(f"# p ja\n{badge}\n", encoding="utf-8")
    (root / "README.zh-CN.md").write_text(f"# p zh\n{badge}\n", encoding="utf-8")
    return root


def test_real_run_bumps_every_translated_readme(tmp_path: Path) -> None:
    root = _plugin(tmp_path)
    _stage([])(root, "4.0.0", "5.0.0", False)
    for name in ("README.md", "README.ja.md", "README.zh-CN.md"):
        text = (root / name).read_text(encoding="utf-8")
        assert "version-5.0.0-blue" in text, name
        assert "version-4.0.0-blue" not in text, name


def test_dry_run_lists_every_file_and_writes_nothing(tmp_path: Path) -> None:
    root = _plugin(tmp_path)
    msgs: list[str] = []
    _stage(msgs)(root, "4.0.0", "5.0.0", True)
    would = [m for m in msgs if "Would update badge" in m]
    assert len(would) == 3, msgs
    assert any("README.ja.md" in m for m in would)
    assert any("README.zh-CN.md" in m for m in would)
    assert "version-4.0.0-blue" in (root / "README.ja.md").read_text(encoding="utf-8")


def test_drifted_translation_uses_the_regex_fallback(tmp_path: Path) -> None:
    root = _plugin(tmp_path)
    (root / "README.ja.md").write_text("version-3.9.0-blue\n", encoding="utf-8")
    _stage([])(root, "4.0.0", "5.0.0", False)
    assert (root / "README.ja.md").read_text(encoding="utf-8") == "version-5.0.0-blue\n"


def test_translation_without_badge_is_warned(tmp_path: Path) -> None:
    root = _plugin(tmp_path)
    (root / "README.ko.md").write_text("# no badge\n", encoding="utf-8")
    msgs: list[str] = []
    _stage(msgs)(root, "4.0.0", "5.0.0", False)
    assert any("WARNING" in m and "README.ko.md" in m for m in msgs), msgs
