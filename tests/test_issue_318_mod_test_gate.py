"""The emitted publish.py tests a mod with `claude plugin test` (issue #318 item 4).

Two-sided: a mod (hooks.json lists modules) is BLOCKED when it has no test file,
when the claude CLI is missing, or when `claude plugin test` fails, and passes
only when that command passes; a plain plugin is untouched. The tests execute
the EMITTED `_is_mod` and `_mod_test_gate`, not a copy.
"""

from __future__ import annotations

import ast
import atexit
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from scripts.generate_plugin_repo import PluginParams, gen_publish_py  # noqa: E402

_PARAMS = PluginParams(
    name="my-test-plugin",
    description="A test plugin",
    author="Test Author",
    author_email="test@example.com",
    license="MIT",
    python_version="3.12",
    github_owner="test-owner",
    marketplace="test-marketplace",
    version="0.1.0",
)


def _load(calls: list[list[str]], exit_code: int, which: str | None) -> dict[str, Any]:
    tree = ast.parse(gen_publish_py(_PARAMS))
    wanted = {"_MOD_TEST_TIMEOUT_S", "_MOD_TEST_SKIP_DIRS", "_is_mod", "_has_mod_test_file", "_mod_test_gate"}
    keep = [
        n
        for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in wanted)
        or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in wanted for t in n.targets))
    ]
    assert len(keep) == 5, "emitted publish.py lost the mod test gate"
    # Import the two emitted functions as a real module (no exec/eval); the
    # names they use are then replaced on the module, which they read at call time.
    workdir = Path(tempfile.mkdtemp(prefix="emitted-mod-gate-"))
    atexit.register(shutil.rmtree, workdir, True)
    source = "import json\nimport os\nimport shutil\nimport subprocess\nfrom pathlib import Path\n\n" + "\n\n".join(
        ast.unparse(n) for n in keep
    )
    module_file = workdir / "emitted_mod_gate.py"
    module_file.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("emitted_mod_gate", module_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if exit_code < 0:
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, exit_code)

    namespace = vars(mod)
    namespace.update(
        shutil=SimpleNamespace(which=lambda _name: which),
        cprint=lambda _msg: None,
        BOLD="",
        RED="",
        GREEN="",
        NC="",
        _test_suite_timeout=lambda: 5.0,
        run=fake_run,
    )
    return namespace


def _plugin(root: Path, *, mod: bool, with_test: bool) -> Path:
    (root / "hooks").mkdir()
    doc: dict[str, Any] = {"modules": ["./register.ts"]} if mod else {"hooks": {}}
    (root / "hooks" / "hooks.json").write_text(json.dumps(doc), encoding="utf-8")
    if with_test:
        (root / "hooks" / "register.test.ts").write_text("// t\n", encoding="utf-8")
    return root


def test_plain_plugin_is_not_a_mod_and_runs_nothing(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, 0, "/bin/claude")
    root = _plugin(tmp_path, mod=False, with_test=False)
    assert ns["_is_mod"](root) is False
    assert ns["_mod_test_gate"](root) == 0
    assert calls == []


def test_mod_without_test_file_is_blocked(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, 0, "/bin/claude")
    root = _plugin(tmp_path, mod=True, with_test=False)
    assert ns["_mod_test_gate"](root) == 1
    assert calls == []


def test_mod_without_claude_cli_is_blocked(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, 0, None)
    root = _plugin(tmp_path, mod=True, with_test=True)
    assert ns["_mod_test_gate"](root) == 1
    assert calls == []


def test_mod_with_failing_tests_is_blocked(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, 1, "/bin/claude")
    root = _plugin(tmp_path, mod=True, with_test=True)
    assert ns["_mod_test_gate"](root) == 1
    assert calls == [["claude", "plugin", "test", str(root)]]


def test_mod_with_passing_tests_passes(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, 0, "/bin/claude")
    root = _plugin(tmp_path, mod=True, with_test=True)
    assert ns["_mod_test_gate"](root) == 0
    assert calls == [["claude", "plugin", "test", str(root)]]


def test_vendored_test_file_does_not_count(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, 0, "/bin/claude")
    root = _plugin(tmp_path, mod=True, with_test=False)
    vendored = root / "node_modules" / "dep"
    vendored.mkdir(parents=True)
    (vendored / "x.test.ts").write_text("// t\n", encoding="utf-8")
    assert ns["_mod_test_gate"](root) == 1
    assert calls == []


def test_malformed_hooks_json_is_blocked_not_skipped(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, 0, "/bin/claude")
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "hooks.json").write_text("{not json", encoding="utf-8")
    assert ns["_is_mod"](tmp_path) is None
    assert ns["_mod_test_gate"](tmp_path) == 1
    assert calls == []


def test_timeout_is_a_block_not_a_traceback(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    ns = _load(calls, -1, "/bin/claude")
    root = _plugin(tmp_path, mod=True, with_test=True)
    assert ns["_mod_test_gate"](root) == 1


def test_both_test_stages_call_the_gate() -> None:
    tree = ast.parse(gen_publish_py(_PARAMS))
    for stage in ("run_gate", "stage_tests"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == stage)
        called = [
            c
            for c in ast.walk(fn)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "_mod_test_gate"
        ]
        assert called, f"{stage} no longer calls _mod_test_gate"


@pytest.mark.skipif(shutil.which("claude") is None, reason="claude CLI not installed")
def test_real_claude_plugin_test_command_exists() -> None:
    r = subprocess.run(  # noqa: S603
        ["claude", "plugin", "test", "--help"], capture_output=True, text=True, check=False
    )
    assert r.returncode == 0 and "Run a mod's tests" in r.stdout
