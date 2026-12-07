#!/usr/bin/env python3
"""Every caller of the canon publish.py shared wrappers passes a fixed program.

Why (TRDD-Z8LSK2MB): the wrappers `run()` and `_submod_run()` carry no
`# ubs:ignore[python.taint.command]` marker any more, so UBS reports a caller that
feeds an attacker-chosen program into them. The callers whose argv carries a value
read from outside the repository (a version, a tag, a tag message) use
`run_program()` / `_submod_run_program()` instead, which take the program as a
separate argument and build the argv at the subprocess call. This test keeps the
property both shapes rely on true: for `run` / `_submod_run` the first element of
every argv is a string literal (directly, or through a local name that is only ever
bound to list/tuple literals starting with a string literal); for `run_program` /
`_submod_run_program` the program argument is itself a string literal. The wrappers
must also only ever be CALLED, never passed or aliased, or a call could escape this
scan.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import generate_plugin_repo as gen  # noqa: E402

WRAPPERS = ("run", "_submod_run", "run_program", "_submod_run_program")
# These take the program as its own first argument; the others take a whole argv.
PROGRAM_WRAPPERS = ("run_program", "_submod_run_program")
MIN_CALL_SITES = 10
# After the tainted callers moved to the program wrappers: 6 run_program callers (standard).
MIN_PROGRAM_CALL_SITES = 6
# Methods that can replace the first element of a list bound to a local name.
_FIRST_ELEMENT_MUTATORS = {"insert", "pop", "remove", "clear", "reverse", "sort", "__setitem__"}
_FUNC_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _render(profile: str) -> str:
    params = gen.PluginParams(
        name="sample-mod",
        description="d",
        author="T",
        author_email="t@example.com",
        github_owner="acme",
        marketplace="acme-market",
        github_repo="sample-repo",
    )
    return gen.gen_publish_py(params, profile)


def _is_literal_argv(node: ast.AST | None) -> bool:
    """List/Tuple literal whose first element is a plain str constant."""
    return (
        isinstance(node, (ast.List, ast.Tuple))
        and bool(node.elts)
        and isinstance(node.elts[0], ast.Constant)
        and isinstance(node.elts[0].value, str)
    )


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}


def _enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST:
    cur = parents.get(node)
    while cur is not None and not isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
        cur = parents.get(cur)
    return cur


def _scope_nodes(scope: ast.AST):
    """Nodes of `scope` itself, not of functions nested inside it."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _FUNC_NODES):
            stack.extend(ast.iter_child_nodes(node))


def _name_is_literal_argv(name: str, scope: ast.AST, parents: dict[ast.AST, ast.AST]) -> str | None:
    """None when every binding of `name` in `scope` keeps a literal program first; else the reason."""
    bound = False
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        every = scope.args.posonlyargs + scope.args.args + scope.args.kwonlyargs
        every += [a for a in (scope.args.vararg, scope.args.kwarg) if a is not None]
        if any(a.arg == name for a in every):
            return f"{name!r} is a parameter"
    for node in _scope_nodes(scope):
        if isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return f"{name!r} is declared global/nonlocal"
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
            parent = parents[node]
            if isinstance(parent, ast.Assign) and parent.targets == [node] and _is_literal_argv(parent.value):
                bound = True
            elif (
                isinstance(parent, ast.AugAssign)
                and isinstance(parent.op, ast.Add)
                and isinstance(parent.value, (ast.List, ast.Tuple))
            ):
                continue  # appends only: the first element stays the literal one
            else:
                return f"{name!r} is bound at line {node.lineno} by something other than a literal argv"
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == name
            and isinstance(node.ctx, (ast.Store, ast.Del))
        ):
            return f"{name!r} item is assigned or deleted at line {node.lineno}"
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == name
            and node.func.attr in _FIRST_ELEMENT_MUTATORS
        ):
            return f"{name!r}.{node.func.attr}() can replace the first element (line {node.lineno})"
    return None if bound else f"{name!r} is never bound in this function"


def scan_wrapper_callers(source: str) -> tuple[dict[str, int], list[str]]:
    """Return (call sites found per wrapper, failure messages)."""
    tree = ast.parse(source)
    parents = _parents(tree)
    found = {w: 0 for w in WRAPPERS}
    failures: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Name) and node.id in WRAPPERS and isinstance(node.ctx, ast.Load)):
            continue
        call = parents.get(node)
        if not (isinstance(call, ast.Call) and call.func is node):
            failures.append(f"line {node.lineno}: {node.id} used as a value, not called")
            continue
        found[node.id] += 1
        segment = ast.get_source_segment(source, call) or "<no source>"
        where = f"line {call.lineno}: {segment.splitlines()[0]}"
        if node.id in PROGRAM_WRAPPERS:
            # The program is its own argument: it must be a plain str literal at the call.
            program = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "program"), None)
            if program is None:
                failures.append(f"{where}: no program passed")
            elif not (isinstance(program, ast.Constant) and isinstance(program.value, str)):
                failures.append(f"{where}: program is {type(program).__name__}, not a str literal")
            continue
        argv = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "cmd"), None)
        if argv is None:
            failures.append(f"{where}: no argv passed")
        elif isinstance(argv, ast.Name):
            reason = _name_is_literal_argv(argv.id, _enclosing_scope(call, parents), parents)
            if reason:
                failures.append(f"{where}: {reason}")
        elif not _is_literal_argv(argv):
            failures.append(f"{where}: argv is {type(argv).__name__}, not a literal list with a str first element")
    return found, failures


@pytest.mark.parametrize("profile", (gen.PROFILE_STANDARD, "submodule-build"))
def test_every_wrapper_caller_passes_a_fixed_program(profile: str) -> None:
    found, failures = scan_wrapper_callers(_render(profile))
    assert found["run"] >= MIN_CALL_SITES, found
    # The moved callers must stay visible to this scan, or deleting them would pass silently.
    assert found["run_program"] >= MIN_PROGRAM_CALL_SITES, found
    if profile == "submodule-build":
        assert found["_submod_run"] >= MIN_CALL_SITES, found
        assert found["_submod_run_program"] >= 1, found
    assert failures == []


_TAINTED_CALLER = "\n\ndef _planted_caller():\n    run([os.environ[\"X\"], \"x\"])\n"
_TAINTED_PROGRAM_CALLER = "\n\ndef _planted_caller():\n    run_program(os.environ[\"X\"], [])\n"
_TAINTED_NAME_CALLER = "\n\ndef _planted_caller():\n    _cmd = [os.environ[\"X\"]]\n    run(_cmd)\n"


@pytest.mark.parametrize(
    "planted",
    [
        _TAINTED_CALLER,
        _TAINTED_NAME_CALLER,
        _TAINTED_CALLER.replace("run(", "_submod_run("),
        _TAINTED_NAME_CALLER.replace("run(", "_submod_run("),
        "\n\ndef _planted_caller(argv):\n    run(argv)\n",
        "\n\ndef _planted_caller():\n    run([*sys.argv[1:]])\n",
        "\n\ndef _planted_caller():\n    run(sys.argv[1:])\n",
        "\n\ndef _planted_caller():\n    run(f\"{sys.argv[1]} x\".split())\n",
        "\n\ndef _planted_caller():\n    c = [\"git\"]\n    c = sys.argv\n    run(c)\n",
        "\n\ndef _planted_caller():\n    c = [\"git\"]\n    c[0] = sys.argv[1]\n    run(c)\n",
        "\n\ndef _planted_caller():\n    run(never_bound)\n",
        "\n\ndef _planted_caller():\n    r = run\n    r([sys.argv[1]])\n",
        "\n\ndef _planted_caller():\n    list(map(run, [[sys.argv[1]]]))\n",
        _TAINTED_PROGRAM_CALLER,
        _TAINTED_PROGRAM_CALLER.replace("run_program(", "_submod_run_program("),
        "\n\ndef _planted_caller():\n    p = os.environ[\"X\"]\n    run_program(p, [])\n",
        "\n\ndef _planted_caller():\n    run_program(program=os.environ[\"X\"], args=[])\n",
        "\n\ndef _planted_caller():\n    run_program(f\"{sys.argv[1]}\", [])\n",
        "\n\ndef _planted_caller(program):\n    run_program(program, [])\n",
        "\n\ndef _planted_caller():\n    run_program()\n",
        "\n\ndef _planted_caller():\n    r = run_program\n    r(sys.argv[1], [])\n",
    ],
    ids=[
        "environ-literal-list", "environ-via-name", "submod-environ-literal-list", "submod-environ-via-name",
        "parameter", "starred-first", "subscript", "fstring", "rebound-name", "item-assigned",
        "never-bound", "alias", "passed-as-value",
        "program-environ", "submod-program-environ", "program-via-name", "program-keyword",
        "program-fstring", "program-parameter", "program-missing", "program-alias",
    ],
)
def test_guard_reports_planted_tainted_caller(planted: str) -> None:
    """Negative controls: the guard must fail on each planted caller (and pass on the clean render)."""
    clean = _render("submodule-build")
    assert scan_wrapper_callers(clean)[1] == []
    _, failures = scan_wrapper_callers(clean + planted)
    assert failures, f"guard missed the planted caller: {planted!r}"
