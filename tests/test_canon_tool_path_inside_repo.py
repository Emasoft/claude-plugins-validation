#!/usr/bin/env python3
"""The canon publish.py must not run a tool found in the current directory on Windows.

shutil.which puts the current directory first on Windows (CPython 3.10 to 3.13, also
when ``path=`` is passed) and returns such a hit as a relative path, so a committed
git.exe or trufflehog.exe in the directory publish.py runs from would run. A bare
program name handed to CreateProcess is searched there too. ``_refuse_cwd_hit``
refuses the hit and ``_resolve_argv0`` routes a bare argv[0] through it. An absolute
hit, such as the repository's own .venv/bin (``uv run`` puts it first on PATH), stays
accepted.

Windows is simulated around the REAL ``shutil.which``: ``sys.platform`` is patched to
"win32" and ``shutil._win_path_needs_curdir`` to True, so the test does not depend on
the host OS. With that patch ``which()`` only tries the name plus a PATHEXT suffix, so
the planted file is ``git.EXE`` with PATHEXT set to ``.EXE``; a plain
``git`` file would never be found and the test would pass vacuously.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import generate_plugin_repo as gen  # noqa: E402


@pytest.fixture(scope="module")
def publish(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    params = gen.PluginParams(
        name="sample-mod",
        description="d",
        author="T",
        author_email="t@example.com",
        github_owner="acme",
        marketplace="acme-market",
        github_repo="sample-repo",
    )
    target = tmp_path_factory.mktemp("canon_tool_path") / "scripts" / "publish.py"
    target.parent.mkdir(parents=True)
    target.write_text(gen.gen_publish_py(params), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("canon_publish_under_test", target)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tool(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tool = directory / name
    tool.write_text("", encoding="utf-8")
    tool.chmod(0o755)
    return tool


def _simulate_windows(monkeypatch: pytest.MonkeyPatch, cwd: Path, path_dirs: list[Path]) -> None:
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", os.pathsep.join(str(d) for d in path_dirs))
    # The default PATHEXT is split on os.pathsep, which is ":" on a POSIX host and would leave
    # it as one unusable entry, so the host-independent value is set here.
    monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys.modules["shutil"], "_win_path_needs_curdir", lambda cmd, mode: True, raising=False)


def _planted_cwd(tmp_path: Path, tool: str) -> Path:
    cwd = tmp_path / "cwd"
    _tool(cwd, tool)
    (tmp_path / "empty").mkdir()
    return cwd


def test_windows_cwd_hit_is_refused_for_required_tool(
    publish: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cwd = _planted_cwd(tmp_path, "git.EXE")
    _simulate_windows(monkeypatch, cwd, [tmp_path / "empty"])
    hit = publish.shutil.which("git")
    assert hit is not None and not os.path.isabs(hit), hit  # the unguarded lookup finds the planted file
    with pytest.raises(SystemExit) as exc:
        publish._refuse_cwd_hit("git", hit)
    assert exc.value.code == 1
    assert "git.EXE" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        publish._exe("git")


def test_windows_cwd_hit_reads_as_absent_for_optional_tool(
    publish: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = _planted_cwd(tmp_path, "mypy.EXE")
    _simulate_windows(monkeypatch, cwd, [tmp_path / "empty"])
    hit = publish.shutil.which("mypy")
    assert hit is not None and not os.path.isabs(hit), hit
    assert publish._refuse_cwd_hit("mypy", hit) is None


def test_bare_program_name_is_routed_through_the_guard_on_windows(
    publish: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = _planted_cwd(tmp_path, "git.EXE")
    _simulate_windows(monkeypatch, cwd, [tmp_path / "empty"])
    hit = publish.shutil.which("git")
    assert hit is not None and not os.path.isabs(hit), hit  # the unguarded lookup finds the planted file
    with pytest.raises(SystemExit):
        publish._resolve_argv0(["git", "status"])
    explicit = [str(tmp_path / "somewhere" / "git"), "status"]
    assert publish._resolve_argv0(explicit) == explicit


def test_ensure_gh_auth_exits_with_blocked_only_on_cwd_hit_on_windows(
    publish: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CPV_SKIP_GH_AUTH_CHECK", raising=False)  # the gate must not be bypassed
    cwd = _planted_cwd(tmp_path, "gh.EXE")
    _simulate_windows(monkeypatch, cwd, [tmp_path / "empty"])
    hit = publish.shutil.which("gh")
    assert hit is not None and not os.path.isabs(hit), hit  # the unguarded lookup finds the planted file
    with pytest.raises(SystemExit) as exc:
        publish._ensure_gh_auth("acme", "sample-repo")
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "BLOCKED" in out
    assert "not installed" not in out


def test_tool_in_venv_on_path_is_accepted_on_windows(
    publish: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    tool = _tool(repo / ".venv" / "bin", "mypy.EXE")
    _simulate_windows(monkeypatch, repo, [repo / ".venv" / "bin"])
    hit = publish.shutil.which("mypy")
    assert hit == str(tool)
    assert publish._refuse_cwd_hit("mypy", hit) == str(tool)
    assert publish._exe("mypy") == str(tool)
    assert publish._resolve_argv0(["mypy", "--version"]) == [str(tool), "--version"]


def test_argv_is_unchanged_off_windows(
    publish: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("this control is for hosts that do not search the current directory")
    cwd = _planted_cwd(tmp_path, "git")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert publish.shutil.which("git") is None
    assert publish._refuse_cwd_hit("git", publish.shutil.which("git")) is None
    assert publish._exe("git") == "git"
    assert publish._resolve_argv0(["git", "status"]) == ["git", "status"]



# ── every PATH lookup in the rendered publish.py is guarded or presence-only ──

# Tools whose `shutil.which` result may be tested for presence only (an `if`/`elif`/conditional
# test that never assigns or passes the path on). Each one is executed elsewhere through `_exe`
# or `_resolve_argv0`, which carry the guard. `_tool` is the loop variable of the compiled-
# component gate, executed through `_resolve_argv0`. Anything else needs `_refuse_cwd_hit`.
_PRESENCE_ONLY_TOOLS = frozenset(
    {"uv", "brew", "go", "trufflehog", "shellcheck", "uvx", "gh", "git-cliff", "_tool"}
)


def _refused_by_next_statement(call: ast.AST, parent: dict[ast.AST, ast.AST]) -> bool:
    """True for `v = shutil.which(..)` directly followed by `v = _refuse_cwd_hit("tool", v)`.

    The two-statement form guards the value before anything can use it; any other statement
    between the two, or a different target, does not qualify.
    """
    stmt = parent.get(call)
    if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)):
        return False
    name = stmt.targets[0].id
    holder = parent.get(stmt)
    for field in ("body", "orelse", "finalbody"):
        seq = getattr(holder, field, None)
        if not (isinstance(seq, list) and stmt in seq):
            continue
        nxt = seq[seq.index(stmt) + 1 : seq.index(stmt) + 2]
        if not nxt:
            return False
        follow = nxt[0]
        return (
            isinstance(follow, ast.Assign)
            and len(follow.targets) == 1
            and isinstance(follow.targets[0], ast.Name)
            and follow.targets[0].id == name
            and isinstance(follow.value, ast.Call)
            and isinstance(follow.value.func, ast.Name)
            and follow.value.func.id == "_refuse_cwd_hit"
            and any(isinstance(a, ast.Name) and a.id == name for a in follow.value.args)
        )
    return False


def _unguarded_which_calls(source: str) -> list[str]:
    """Return one "line N: <code>" per `shutil.which` call that is neither guarded nor presence-only."""
    tree = ast.parse(source)
    parent: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    bad: list[str] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "which"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "shutil"
        ):
            continue
        up = parent.get(node)
        if (
            isinstance(up, ast.Call)
            and isinstance(up.func, ast.Name)
            and up.func.id == "_refuse_cwd_hit"
            and node in up.args
        ):
            continue  # wrapped: the Windows current-directory hit is refused
        if _refused_by_next_statement(node, parent):
            continue
        arg = node.args[0] if node.args else None
        tool = arg.value if isinstance(arg, ast.Constant) else (arg.id if isinstance(arg, ast.Name) else None)
        # Walk up through `not`, `and`/`or` and `is None` to the statement that consumes the value.
        child: ast.AST = node
        cur = up
        while cur is not None and (
            isinstance(cur, (ast.UnaryOp, ast.BoolOp))
            or (
                isinstance(cur, ast.Compare)
                and all(isinstance(op, (ast.Is, ast.IsNot)) for op in cur.ops)
                and all(isinstance(c, ast.Constant) and c.value is None for c in cur.comparators)
            )
        ):
            child, cur = cur, parent.get(cur)
        presence = isinstance(cur, (ast.If, ast.IfExp)) and cur.test is child
        if presence and tool in _PRESENCE_ONLY_TOOLS:
            continue
        bad.append(f"line {node.lineno}: {ast.unparse(node)}")
    return bad


@pytest.fixture(scope="module", params=["standard", "submodule-build"])
def rendered(request: pytest.FixtureRequest) -> str:
    params = gen.PluginParams(
        name="sample-mod",
        description="d",
        author="T",
        author_email="t@example.com",
        github_owner="acme",
        marketplace="acme-market",
        github_repo="sample-repo",
    )
    profile = gen.PROFILE_STANDARD if request.param == "standard" else gen.PROFILE_SUBMODULE_BUILD
    return gen.gen_publish_py(params, profile)


def test_every_which_lookup_in_rendered_publish_py_is_guarded_or_presence_only(rendered: str) -> None:
    assert _unguarded_which_calls(rendered) == []
    # `_exe` keeps the one direct, guarded `shutil.which` caller.
    start = rendered.index("def _exe(")
    body = rendered[start : rendered.index("\ndef ", start + 1)]
    assert body.count("shutil.which(") == 1 and "_refuse_cwd_hit(name, shutil.which(name)" in body
    # The three trufflehog lookups (plain, `path=_gobin`, post-install fallback) are all wrapped.
    assert rendered.count("_refuse_cwd_hit(\"trufflehog\", shutil.which(\"trufflehog\"") == 3


@pytest.mark.parametrize(
    "planted",
    [
        "x = shutil.which(\"git\")",  # a bare executed lookup under an arbitrary variable name
        "x = shutil.which(\"go\")",  # a presence-listed tool still fails when its path is assigned
        "if shutil.which(\"curl\"):\n    pass",  # presence-only, but not a listed tool
        "_trufflehog = _trufflehog or shutil.which(\"trufflehog\")",  # `or` fallback assigned
        "subprocess.run([shutil.which(\"git\"), \"status\"])",  # passed on as argv[0]
    ],
)
def test_checker_rejects_a_planted_bare_lookup(rendered: str, planted: str) -> None:
    assert _unguarded_which_calls(rendered + "\n" + planted + "\n") != []



# ── every process launch in the rendered publish.py resolves its program through the guard ──

# The helpers that launch a process for everyone else. Each one routes argv[0] through
# `_resolve_argv0`, so a caller may hand them a bare program name; nothing else may.
_ARGV0_HELPERS = frozenset({"run", "run_program", "_submod_run", "_submod_run_program"})
_PROCESS_FUNCS = frozenset({"run", "Popen", "check_output", "check_call"})


def _is_bare_program(node: ast.AST | None) -> bool:
    """True for a string literal that names a program without a directory part."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "/" not in node.value
        and "\\" not in node.value
    )


def _nearest_assignment(name: str, call: ast.Call, parent: dict[ast.AST, ast.AST]) -> ast.AST | None:
    """Value of the closest assignment to `name` above `call` in the same function (or module), else None."""
    scope: ast.AST | None = parent.get(call)
    while scope is not None and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
        scope = parent.get(scope)
    if scope is None:
        return None
    best: tuple[int, ast.AST] | None = None
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue  # another scope
        stack.extend(ast.iter_child_nodes(node))
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if node.lineno < call.lineno and any(isinstance(t, ast.Name) and t.id == name for t in targets):
            if best is None or node.lineno > best[0]:
                best = (node.lineno, value)
    return best[1] if best else None


def _classify_argv(node: ast.AST | None, call: ast.Call, parent: dict[ast.AST, ast.AST], depth: int = 0) -> str:
    """"bare" (a string literal program, directly or through one assignment), "unresolved" or "ok"."""
    if node is None or depth > 4:
        return "ok"
    if _is_bare_program(node):
        return "bare"
    if isinstance(node, (ast.List, ast.Tuple)):
        if not node.elts:
            return "ok"
        head = node.elts[0]
        if isinstance(head, ast.Name):
            value = _nearest_assignment(head.id, call, parent)
            if value is None:
                return "unresolved"
            return "bare" if _is_bare_program(value) else "ok"
        return "bare" if _is_bare_program(head) else "ok"
    if isinstance(node, ast.Name):
        value = _nearest_assignment(node.id, call, parent)
        if value is None:
            return "unresolved"
        return _classify_argv(value, call, parent, depth + 1)
    return "ok"  # a call such as `_resolve_argv0(..)`, an expression, a starred argument


def _scan_process_calls(source: str) -> tuple[list[str], list[str]]:
    """Return (unguarded, unresolved) descriptions of the process launches in `source`.

    A launch is `subprocess.run/Popen/check_output/check_call` (also through an alias such as
    `import subprocess as _sub`) or `os.exec*`. It is unguarded when its argv is a list or tuple
    literal that starts with a string literal, or a name whose nearest preceding assignment in the
    same function is such a literal (or whose head is a name assigned a string literal); for
    `os.exec*` a string literal program counts too. `[_exe("gh"), ...]`, `[_refuse_cwd_hit(..), ...]`,
    a call result and a whole argv passed through `_resolve_argv0(..)` are accepted, and so are the
    bodies of the argv[0] helpers, which are themselves required to call `_resolve_argv0`. A name
    with no assignment to resolve (a parameter, a loop variable) is "unresolved", never accepted
    silently.
    """
    tree = ast.parse(source)
    parent: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    aliases = {"subprocess"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(a.asname for a in node.names if a.name == "subprocess" and a.asname)
    bad: list[str] = []
    unresolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in _ARGV0_HELPERS:
            routes = any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "_resolve_argv0"
                for c in ast.walk(node)
            )
            if not routes:
                bad.append(f"line {node.lineno}: helper {node.name} does not call _resolve_argv0")
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            continue
        owner, attr = node.func.value.id, node.func.attr
        if not ((owner in aliases and attr in _PROCESS_FUNCS) or (owner == "os" and attr.startswith("exec"))):
            continue
        verdict = _classify_argv(node.args[0] if node.args else None, call=node, parent=parent)
        if verdict == "ok":
            continue
        cur: ast.AST | None = parent.get(node)
        func = "<module>"
        inside_helper = False
        while cur is not None:
            if isinstance(cur, ast.FunctionDef):
                if func == "<module>":
                    func = cur.name
                inside_helper = inside_helper or cur.name in _ARGV0_HELPERS
            cur = parent.get(cur)
        if inside_helper:
            continue
        if verdict == "bare":
            bad.append(f"line {node.lineno}: {ast.unparse(node)[:100]}")
        else:
            unresolved.append(f"{func}: {ast.unparse(node)[:100]}")
    return bad, unresolved


def _unguarded_process_calls(source: str) -> list[str]:
    return _scan_process_calls(source)[0]


def test_every_process_call_in_rendered_publish_py_resolves_its_program(rendered: str) -> None:
    unguarded, unresolved = _scan_process_calls(rendered)
    assert unguarded == []
    # A first argument that is a name with no assignment to follow is never accepted silently: each
    # one is pinned here after its callers were read. gh_with_retry and git_with_retry are the
    # fallback shims whose only callers pass `_resolve_argv0([..])`; `_marketplace_is_registered`
    # takes `claude_bin`, which its only caller got from `_refuse_cwd_hit("claude", shutil.which(..))`.
    # Both profiles were checked: the callers are at the same places in each render.
    assert sorted(unresolved) == [
        "_marketplace_is_registered: subprocess.run([claude_bin, 'plugin', 'marketplace', 'list'], "
        "capture_output=True, text=True, timeou",
        "gh_with_retry: subprocess.run(cmd, timeout=kwargs.pop('timeout', _NET_TIMEOUT_S), **kwargs)",
        "git_with_retry: subprocess.run(cmd, timeout=kwargs.pop('timeout', _NET_TIMEOUT_S), **kwargs)",
    ]
    # The two helpers every profile has are present, so the helper check above is not vacuous.
    defined = {n.name for n in ast.walk(ast.parse(rendered)) if isinstance(n, ast.FunctionDef)}
    assert {"run", "run_program"} <= defined
    if "_SUBMOD_ROOT" in rendered:  # the submodule-build profile adds its own two helpers
        assert {"_submod_run", "_submod_run_program"} <= defined


@pytest.mark.parametrize(
    "planted",
    [
        "subprocess.run([\"gh\", \"release\", \"view\"])",  # a bare program name
        "import subprocess as _sub\n_sub.check_output((\"git\", \"status\"))",  # an aliased module and a tuple argv
        "subprocess.Popen([\"uv\", \"run\"])",
        "os.execvp(\"git\", [\"git\", \"status\"])",  # os.exec* with a bare program
        "def run_program(program, args):\n    return subprocess.run([program, *args])",  # helper skips the guard
        "def _planted():\n    cmd = [\"gh\", \"release\", \"view\"]\n    subprocess.run(cmd)",  # argv list held in a name
        "def _planted():\n    prog = \"gh\"\n    subprocess.run([prog, \"release\"])",  # program held in a name
    ],
)
def test_process_checker_rejects_a_planted_bare_program(rendered: str, planted: str) -> None:
    assert _unguarded_process_calls(rendered + "\n" + planted + "\n") != []


def test_process_checker_accepts_a_guarded_program(rendered: str) -> None:
    planted = (
        "subprocess.run([_exe(\"gh\"), \"release\", \"view\"])\n"
        "subprocess.run(_resolve_argv0([\"gh\", \"x\"]))\n"
        "def _planted():\n"
        "    cmd = [_exe(\"gh\"), \"x\"]\n"
        "    subprocess.run(cmd)\n"
        "    prog = _exe(\"gh\")\n"
        "    subprocess.run([prog, \"x\"])\n"
    )
    assert _unguarded_process_calls(rendered + "\n" + planted + "\n") == []


def test_process_checker_lists_an_unresolvable_name_as_unresolved(rendered: str) -> None:
    planted = "def _planted(cmd):\n    subprocess.run(cmd)\n"
    unguarded, unresolved = _scan_process_calls(rendered + "\n" + planted)
    assert unguarded == []
    assert any(u.startswith("_planted:") for u in unresolved)
