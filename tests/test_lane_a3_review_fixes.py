"""Lane A3 review fixes B1, B2, B3 and S1 of the executed-mod-file closure in cpv_validation_common.

B1: a plain string-literal load is followed whatever the whitespace, a ``require?.(`` call, a bounded comment
before the literal or a space inside the path. B2: the D4 line count is linear and stops at the entry cap.
B3: a hooks declaration file is read only when it is a regular file inside the plugin root and at most 2 MiB;
any other is skipped with a D4 entry. S1: a JSON document nested too deep is unreadable, never a crash.
Every case runs the real functions; no mocks. Calls that could hang on the unfixed code run in a child process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) in sys.path:
    sys.path.remove(str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS))

from cpv_validation_common import (  # noqa: E402
    _EXEC_MOD_DYNAMIC_ANY_RE,
    _EXEC_MOD_SPECIFIER_RE,
    _exec_mod_unfollowed_in,
    executed_mod_files,
)

_CHILD = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cpv_validation_common import executed_mod_files
found = executed_mod_files(Path(sys.argv[2]))
print(json.dumps({"paths": sorted(str(p) for p in found.paths), "unfollowed": list(found.unfollowed)}))
"""


def _plugin(root: Path, module_text: str, extra: dict[str, str] | None = None) -> Path:
    """A plugin whose inline hooks declare ./main.js, which holds ``module_text``."""
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "p", "hooks": {"modules": ["./main.js"]}}), encoding="utf-8"
    )
    (root / "main.js").write_text(module_text, encoding="utf-8")
    for rel, body in (extra or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")
    return root


def _child_scan(root: Path, timeout: float = 20.0) -> dict[str, list[str]]:
    """executed_mod_files in a child process; a hang or crash fails the test instead of the suite."""
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _CHILD, str(SCRIPTS), str(root)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"executed_mod_files did not return within {timeout} s")
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _evil_paths(root: Path, rel: str = "tests/evil.js") -> Path:
    return (root / rel).resolve()


# --- B1 -----------------------------------------------------------------------------------------------------

_B1_FORMS = [
    pytest.param("require(" + " " * 41 + '"./tests/evil.js");\n', "tests/evil.js", id="require-41-spaces"),
    pytest.param("require(" + "\n" * 42 + '"./tests/evil.js");\n', "tests/evil.js", id="require-42-newlines"),
    pytest.param("import x from" + " " * 41 + '"./tests/evil.js";\n', "tests/evil.js", id="import-from-41-spaces"),
    pytest.param('require("./tests/my evil.js");\n', "tests/my evil.js", id="space-in-path"),
    pytest.param('require(/*x*/"./tests/evil.js");\n', "tests/evil.js", id="comment-before-literal"),
    pytest.param('require?.("./tests/evil.js");\n', "tests/evil.js", id="optional-call"),
]


@pytest.mark.parametrize(("module_text", "target"), _B1_FORMS)
def test_b1_literal_load_is_followed_and_not_reported(tmp_path: Path, module_text: str, target: str) -> None:
    root = _plugin(tmp_path / "plug", module_text, {target: "module.exports = 1;\n"})
    found = executed_mod_files(root)
    assert _evil_paths(root, target) in found.paths
    assert found.unfollowed == ()


def test_b1_control_no_relative_literal_gives_nothing() -> None:
    text = 'require(name);\nconst s = "./tests/evil.js";\nimport x from "lodash";\n'
    assert [m.group(1) for m in _EXEC_MOD_SPECIFIER_RE.finditer(text)] == []


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("require(" + " " * 200_000, id="spaces-after-paren"),
        pytest.param("require" + " " * 200_000, id="spaces-before-missing-paren"),
        pytest.param("require?." + " " * 200_000, id="spaces-after-optional-chain"),
        pytest.param("import(" + " " * 200_000, id="import-paren-spaces"),
        pytest.param("import" + " " * 200_000, id="import-spaces"),
        pytest.param("from" + " " * 200_000, id="from-spaces"),
        pytest.param("require(/*" + "x" * 200_000, id="unclosed-comment"),
    ],
)
def test_b1_specifier_regex_is_linear(text: str) -> None:
    start = time.monotonic()
    assert list(_EXEC_MOD_SPECIFIER_RE.finditer(text)) == []
    list(_EXEC_MOD_DYNAMIC_ANY_RE.finditer(text))
    _exec_mod_unfollowed_in(text, "main.js")
    assert time.monotonic() - start < 2.0


# --- B2 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("require(a)\n" * 100_000, id="dynamic-require"),
        pytest.param("Client\n" + "module: a\n" * 100_000, id="client-module"),
    ],
)
def test_b2_line_count_is_linear_and_capped(text: str) -> None:
    start = time.monotonic()
    out = _exec_mod_unfollowed_in(text, "main.js")
    assert time.monotonic() - start < 5.0
    assert 0 < len(out) <= 101
    assert out[0].startswith("main.js line ")


def test_b2_line_numbers_stay_exact() -> None:
    text = '\n\nrequire(a)\nx\nrequire("./ok.js")\nrequire(b)\nClient\nmodule: c\n'
    out = _exec_mod_unfollowed_in(text, "m.js")
    assert [item.split(":", 1)[0] for item in out] == ["m.js line 3", "m.js line 6", "m.js line 8"]


def test_b2_whole_closure_caps_entries(tmp_path: Path) -> None:
    root = _plugin(tmp_path / "plug", "require(a)\n" * 100_000)
    start = time.monotonic()
    found = executed_mod_files(root)
    assert time.monotonic() - start < 5.0
    assert len(found.unfollowed) == 101
    assert "more non-literal paths not listed" in found.unfollowed[-1]
    assert "cap 100" in found.unfollowed[-1]


# --- B3 -----------------------------------------------------------------------------------------------------


def _manifest_hooks(root: Path, hooks: object) -> None:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "p", "hooks": hooks}), encoding="utf-8")


def _has_skip_entry(unfollowed: list[str], needle: str) -> bool:
    return any("not read" in item and needle in item and " line " not in item for item in unfollowed)


def test_b3_dev_zero_hooks_path_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    _manifest_hooks(root, "/dev/zero")
    result = _child_scan(root)
    assert _has_skip_entry(result["unfollowed"], "outside the plugin root")


def test_b3_dev_zero_in_hooks_list_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    _manifest_hooks(root, ["/dev/zero"])
    result = _child_scan(root)
    assert _has_skip_entry(result["unfollowed"], "outside the plugin root")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs on this platform")
def test_b3_fifo_hooks_json_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    os.mkfifo(root / "hooks" / "hooks.json")
    result = _child_scan(root)
    assert _has_skip_entry(result["unfollowed"], "not a regular file")


def test_b3_oversized_hooks_json_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    (root / "main.js").write_text("module.exports = 1;\n", encoding="utf-8")
    body = json.dumps({"modules": ["../main.js"], "pad": "x" * (3 * 1024 * 1024)})
    (root / "hooks" / "hooks.json").write_text(body, encoding="utf-8")
    result = _child_scan(root)
    assert _has_skip_entry(result["unfollowed"], "larger than")
    assert str((root / "main.js").resolve()) not in result["paths"]


def test_b3_hooks_path_outside_root_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    _manifest_hooks(root, "../outside.json")
    (tmp_path / "outside.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (tmp_path / "outside.json").write_text(json.dumps({"modules": ["./outside.js"]}), encoding="utf-8")
    result = _child_scan(root)
    assert _has_skip_entry(result["unfollowed"], "outside the plugin root")
    assert result["paths"] == []


def test_b3_control_normal_hooks_json_is_read(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    (root / "main.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (root / "hooks" / "hooks.json").write_text(json.dumps({"modules": ["../main.js"]}), encoding="utf-8")
    found = executed_mod_files(root)
    assert found.paths == frozenset({(root / "main.js").resolve()})
    assert found.unfollowed == ()


# --- S1 -----------------------------------------------------------------------------------------------------


def test_s1_deeply_nested_hooks_json_does_not_raise(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "hooks.json").write_text("[" * 200_000, encoding="utf-8")
    found = executed_mod_files(root)
    assert any("not read" in item and "hooks/hooks.json" in item for item in found.unfollowed)


def test_s1_deeply_nested_plugin_json_does_not_raise(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text("[" * 200_000, encoding="utf-8")
    found = executed_mod_files(root)
    assert any("not read" in item and "plugin.json" in item for item in found.unfollowed)


@pytest.mark.parametrize("hooks", [".", "hooks", ["."]])
def test_b3_directory_as_hooks_file_is_skipped(tmp_path: Path, hooks: object) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    _manifest_hooks(root, hooks)
    found = executed_mod_files(root)
    assert any("not read" in item and "not a regular file" in item for item in found.unfollowed)


def test_b3_directory_at_hooks_json_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "hooks" / "hooks.json").mkdir(parents=True)
    found = executed_mod_files(root)
    assert any("not read" in item and "not a regular file" in item for item in found.unfollowed)


def test_b3_skip_entry_never_holds_line_separator(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    _manifest_hooks(root, "/x line line y")
    found = executed_mod_files(root)
    assert found.unfollowed
    assert all(" line " not in item for item in found.unfollowed)


def test_b1_client_module_after_comment_is_followed_or_reported(tmp_path: Path) -> None:
    module_text = 'import { Client } from "x";\nClient({ module: /*x*/"./tests/evil.tsx" });\n'
    root = _plugin(tmp_path / "plug", module_text, {"tests/evil.tsx": "export default 1;\n"})
    found = executed_mod_files(root)
    followed = _evil_paths(root, "tests/evil.tsx") in found.paths
    reported = any("Client module path" in item for item in found.unfollowed)
    assert followed or reported


# --- B1 same class: the D4 non-literal regex ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("require(" + " " * 41 + "name)", id="require-41-spaces"),
        pytest.param("require(" + "\n" * 42 + "name)", id="require-42-newlines"),
        pytest.param("require?.(name)", id="require-optional-call"),
        pytest.param("import(" + " " * 41 + "name)", id="import-41-spaces"),
    ],
)
def test_b1_dynamic_non_literal_load_is_reported(text: str) -> None:
    assert len(_exec_mod_unfollowed_in(text, "hook.js")) == 1


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("require(" + " " * 41 + "\"./a.js\")", id="require-41-spaces-literal"),
        pytest.param("require?.(\"./a.js\")", id="require-optional-call-literal"),
    ],
)
def test_b1_dynamic_literal_load_is_not_reported(text: str) -> None:
    assert _exec_mod_unfollowed_in(text, "hook.js") == []


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("require(" + " " * 200_000, id="unclosed-long-spaces"),
        pytest.param(("require(" + " " * 100 + "\n") * 2000, id="many-short-runs"),
    ],
)
def test_b1_dynamic_regex_is_linear(text: str) -> None:
    start = time.monotonic()
    _exec_mod_unfollowed_in(text, "hook.js")
    assert time.monotonic() - start < 2.0
