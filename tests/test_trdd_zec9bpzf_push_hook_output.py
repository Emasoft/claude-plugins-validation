"""TRDD-ZEC9BPZF: the generated publish.py echoes the pre-push hook's stdout on a release push.

The pre-push hook runs ``publish.py --gate`` and prints its refusal reason on stdout. The release
push captures both streams (so the retry classifier can read stderr), and the old code echoed only
stderr, so the reason was lost. Real git, a real local bare remote, a real hook script: no mocks.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

gpr = importlib.import_module("scripts.generate_plugin_repo")
prof = importlib.import_module("scripts.cpv_pipeline_profile")

from test_canon_143_genrepo import (
    _params,  # type: ignore[import-not-found]  # noqa: E402
)

_PROFILES = [
    prof.PROFILE_STANDARD,
    prof.PROFILE_REMOTE_VALIDATION,
    prof.PROFILE_SUBMODULE_BUILD,
    prof.PROFILE_BINARY_RELEASE,
]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _emit(tmp_path: Path, *, with_resilience: bool) -> Any:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    path = scripts / "publish.py"
    path.write_text(gpr.gen_publish_py(_params()), encoding="utf-8")
    if with_resilience:
        (scripts / "cpv_network_resilience.py").write_text(gpr.gen_cpv_network_resilience_py(), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"emitted_publish_zec_{uuid.uuid4().hex}", path)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._publish_remote_override = None
    module._publish_remote_cache = None
    # Issue 283: the committed-candidate validation needs uvx and a network; it has its own tests in
    # test_issue_283_validate_committed_candidate.py. This test is about the push, so stub that step.
    module._validate_committed_candidate = lambda root, sha: 0
    return module


class _World:
    """A work repo pushing to a local bare remote, with a repo-local pre-push hook."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.bare = tmp_path / "owner" / "repo.git"
        self.bare.mkdir(parents=True)
        _git(self.bare, "init", "--bare", "-q", "-b", "master")
        self.root = tmp_path / "work"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "master")
        _git(self.root, "config", "user.email", "t@example.invalid")
        _git(self.root, "config", "user.name", "t")
        manifest = self.root / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"name": "my-plugin", "version": "1.0.1"}), encoding="utf-8")
        _git(self.root, "add", ".claude-plugin/plugin.json")
        # Same subject stage_commit_and_push expects, so it skips its commit step.
        _git(self.root, "commit", "-q", "-m", "chore: bump version to 1.0.1")
        _git(self.root, "remote", "add", "origin", str(self.bare))
        _git(self.root, "push", "-q", "origin", "master")
        self.marker = tmp_path / "hook-ran.txt"

    def install_hook(self, kind: str, code: int) -> None:
        """Install a pre-push hook that logs a run, prints to both streams, and exits with ``code``."""
        hook = self.root / ".git" / "hooks" / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            f"echo ran >> '{self.marker}'\n"
            f"echo ZEC-HOOK-STDOUT-{kind}\n"
            f"echo ZEC-HOOK-STDERR-{kind} >&2\n"
            f"exit {code}\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        # A global core.hooksPath would bypass .git/hooks; pin this repo to its own hooks dir.
        _git(self.root, "config", "core.hooksPath", str(hook.parent))

    def hook_runs(self) -> int:
        return len(self.marker.read_text(encoding="utf-8").splitlines())

    def refs(self) -> str:
        return _git(self.bare, "for-each-ref")


@pytest.fixture(autouse=True)
def _isolation() -> Iterator[None]:
    saved_path = sys.path[:]
    saved_mod = sys.modules.get("cpv_network_resilience")
    try:
        yield
    finally:
        sys.path[:] = saved_path
        sys.modules.pop("cpv_network_resilience", None)
        if saved_mod is not None:
            sys.modules["cpv_network_resilience"] = saved_mod


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CPV_SKIP_GH_AUTH_CHECK", "1")
    for name in ("CPV_PUBLISH_REMOTE", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(name, raising=False)


def test_refused_push_echoes_hook_stdout_once_and_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A hook that refuses the push (primary retry wrapper): its stdout reason is echoed exactly once, stderr too."""
    sys.modules.pop("cpv_network_resilience", None)
    mod = _emit(tmp_path, with_resilience=True)
    assert mod.git_with_retry.__module__ == "cpv_network_resilience"
    world = _World(tmp_path)
    world.install_hook("REFUSED", 1)
    before = world.refs()
    with pytest.raises(subprocess.CalledProcessError):
        mod.stage_commit_and_push(world.root, "1.0.1", False)
    captured = capsys.readouterr()
    # Both streams: git 2.56.1 passes a hook's stdout on its stdout; another git may use stderr.
    assert (captured.out + captured.err).count("ZEC-HOOK-STDOUT-REFUSED") == 1
    assert "ZEC-HOOK-STDERR-REFUSED" in captured.err
    assert world.hook_runs() == 1
    assert world.refs() == before


def test_passing_push_echoes_hook_stdout_and_lands_tag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A hook that passes the push (primary retry wrapper): its stdout is echoed once and the tag lands."""
    sys.modules.pop("cpv_network_resilience", None)
    mod = _emit(tmp_path, with_resilience=True)
    world = _World(tmp_path)
    world.install_hook("PASSED", 0)
    mod.stage_commit_and_push(world.root, "1.0.1", False)
    passed = capsys.readouterr()
    assert (passed.out + passed.err).count("ZEC-HOOK-STDOUT-PASSED") == 1
    assert "refs/tags/v1.0.1" in world.refs()


def test_fallback_wrapper_refused_push_shows_hook_stdout_once(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    """Without cpv_network_resilience (nothing captured) the hook's stdout reaches the terminal exactly once."""
    sys.modules["cpv_network_resilience"] = None  # type: ignore[assignment]  # forces ImportError in the emitted module
    mod = _emit(tmp_path, with_resilience=False)
    assert mod.git_with_retry.__module__ == mod.__name__
    world = _World(tmp_path)
    world.install_hook("REFUSED", 1)
    with pytest.raises(subprocess.CalledProcessError):
        mod.stage_commit_and_push(world.root, "1.0.1", False)
    captured = capfd.readouterr()
    assert (captured.out + captured.err).count("ZEC-HOOK-STDOUT-REFUSED") == 1


def _is_attr(node: ast.AST, owner: str, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == owner
    )


@pytest.mark.parametrize("profile", _PROFILES)
def test_rendered_push_echoes_stdout_before_stderr(profile: str) -> None:
    """Every rendered profile echoes the hook's stdout before stderr, in the handler and after a successful push."""
    tree = ast.parse(gpr.gen_publish_py(_params(), profile))
    funcs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "stage_commit_and_push"]
    assert len(funcs) == 1
    func = funcs[0]

    handlers = [n for n in ast.walk(func) if isinstance(n, ast.ExceptHandler) and n.name == "_push_exc"]
    assert len(handlers) == 1
    handler = handlers[0]
    printed: dict[str, int] = {}
    for call in ast.walk(handler):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "print" and call.args:
            for attr in ("output", "stderr"):
                if _is_attr(call.args[0], "_push_exc", attr):
                    printed[attr] = call.lineno
    assert set(printed) == {"output", "stderr"}
    assert printed["output"] < printed["stderr"]
    last = handler.body[-1]
    assert isinstance(last, ast.Raise) and last.exc is None

    tests = {
        attr: [n.lineno for n in ast.walk(func) if isinstance(n, ast.If) and _is_attr(n.test, "_push_res", attr)]
        for attr in ("stdout", "stderr")
    }
    assert len(tests["stdout"]) == 1 and len(tests["stderr"]) == 1
    assert tests["stdout"][0] < tests["stderr"][0]
