"""TRDD-DH9JVMUC: launch commands printed by CPV use uvx and the absolute install path.

A printed command that runs a CPV script must not depend on the current directory or on an
interpreter inside the scanned plugin. cpv_run_command builds that command; these tests pin it.
"""

from __future__ import annotations

import ast
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp
from cpv_launch_hint import cpv_run_command

# The first .py file named after "uv run", with or without a folder in front of it.
PRINTED_RE = re.compile(r"uv run\b[^\n`]*?(?:[\s\x22\x27/])([\w.-]+\.py)\b")
# (file, script) pairs that do not name a file of the scanned plugin. The generated publish.py prints
# this one only when the user's own repository holds that script, and it runs in that repository.
EXEMPT_SITES = {("generate_plugin_repo.py", "set_marketplace_pat.py")}
EXEMPT_NAMES = {
    "publish.py",
    "cpv_network_resilience.py",
    "setup-hooks.py",
    "render_readme_table.py",
    "sync_marketplace_versions.py",
    "update_catalog.py",
}
SKIPPED_FILES = {"publish.py", "cpv_security_benchmark.py", "cpv_validate_benchmark.py"}


def find_printed_script_runs(text: str) -> list[str]:
    """Return the CPV script names that a uv run command in text would run.

    A command split over lines with a trailing backslash is joined first: the old launcher
    epilog had that shape.
    """
    joined = re.sub(r"\\\n\s*", " ", text)
    hits: list[str] = []
    for match in PRINTED_RE.finditer(joined):
        name = match.group(1)
        if (SCRIPTS / name).is_file() and name not in EXEMPT_NAMES:
            hits.append(name)
    return hits


def _prints_whole_docstring(tree: ast.AST) -> bool:
    """True unless every use of __doc__ keeps only its first part or tests it in a condition.

    Only split(...)[0] and splitlines()[0] keep the first part; any other use counts as printing.
    """
    partial: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.IfExp)):
            partial.update(id(inner) for inner in ast.walk(node.test))
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == 0
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr in {"split", "splitlines"}
        ):
            partial.update(id(inner) for inner in ast.walk(node.value.func.value))
    return any(
        isinstance(node, ast.Name) and node.id == "__doc__" and id(node) not in partial for node in ast.walk(tree)
    )


def _built_strings(path: Path) -> list[tuple[int, str]]:
    """Return (line, text) for every string a file builds, skipping docstrings."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    uses_doc = _prints_whole_docstring(tree)
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.Module) and uses_doc:
            continue
        first = node.body[0] if node.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            doc_ids.add(id(first.value))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
            found.append((node.lineno, text))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            found.append((node.lineno, node.value))
    return found


def test_helper_builds_uvx_command_with_absolute_path_and_quoted_args():
    result = cpv_run_command("validate_plugin.py", "a b;$(x)")
    assert result.startswith("uvx ")
    assert str(SCRIPTS / "validate_plugin.py") in result
    assert "a b;$(x)" in shlex.split(result)


def test_finder_flags_bare_uv_run_and_accepts_helper_form():
    bare = "print(\"uv run python scripts/validate_plugin.py x\")"
    assert find_printed_script_runs(bare) == ["validate_plugin.py"]
    assert find_printed_script_runs("uv run manage_plugin.py --dev-link x") == ["manage_plugin.py"]
    split = "uv run --with pyyaml \\\n    python \"${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py\" plugin x"
    assert find_printed_script_runs(split) == ["remote_validation.py"]
    assert find_printed_script_runs(cpv_run_command("validate_plugin.py", "x")) == []


def test_only_a_docstring_cut_to_its_first_part_is_not_printed():
    assert _prints_whole_docstring(ast.parse("P(description=__doc__)"))
    assert _prints_whole_docstring(ast.parse("print(__doc__)"))
    assert _prints_whole_docstring(ast.parse("print(chr(10).join(__doc__.splitlines()))"))
    assert _prints_whole_docstring(ast.parse("P(epilog=(__doc__ or \"\").replace(\"a\", \"b\"))"))
    assert not _prints_whole_docstring(ast.parse("P(description=__doc__.splitlines()[0])"))
    assert not _prints_whole_docstring(ast.parse("P(description=__doc__.split(\"x\")[0] if __doc__ else None)"))


@pytest.mark.parametrize(
    "name", ["cpv_pack_components.py", "migrate_marketplace.py", "standardize_plugin.py", "standardize_marketplace.py"]
)
def test_help_shows_the_real_script_path(name):
    """CLAUDE_PLUGIN_ROOT is not set in a plain terminal, so the help must print the absolute path."""
    done = subprocess.run(
        [sys.executable, str(SCRIPTS / name), "--help"], capture_output=True, text=True, timeout=300, check=False
    )
    assert done.returncode == 0, done.stderr
    assert str(SCRIPTS / "") in done.stdout
    assert "CLAUDE_PLUGIN_ROOT}/scripts" not in done.stdout
    assert "{run_command}" not in done.stdout


def test_no_printed_command_runs_a_bare_uv_run_script():
    failures: list[str] = []
    for path in sorted(SCRIPTS.glob("*.py")):
        if path.name in SKIPPED_FILES:
            continue
        for line, text in _built_strings(path):
            for name in find_printed_script_runs(text):
                if (path.name, name) in EXEMPT_SITES:
                    continue
                failures.append(f"{path.name}:{line}: {text.strip()[:200]!r} (runs {name})")
    assert not failures, "bare uv run script commands still printed:\n" + "\n".join(failures)


def test_no_plugin_hint_try_line_passes_spaced_and_substituted_path_as_one_argument(tmp_path):
    root = tmp_path / "parent"
    sub = root / "my plugin $(x)"
    (sub / ".claude-plugin").mkdir(parents=True)
    (sub / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    hint = vp._format_no_plugin_found_hint(root)
    try_lines = [line for line in hint.splitlines() if line.lstrip().startswith("Try:")]
    assert len(try_lines) == 1
    tokens = shlex.split(try_lines[0].strip())
    assert tokens[-1] == str(sub)
