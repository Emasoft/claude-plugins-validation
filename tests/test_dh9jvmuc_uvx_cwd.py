"""TRDD-DH9JVMUC: CPV never starts uv/uvx with a working directory inside the scanned plugin.

uv and uvx read project configuration (pyproject.toml, uv.toml, .python-version, ...)
from their working directory and its parents. A launch that inherits a cwd inside the
plugin under scan lets that plugin steer the scanner's own environment. Each test runs
with the process cwd INSIDE a fake plugin, passes the plugin as ".", intercepts the
process launch and checks: the launch cwd exists, is not inside the plugin, and every
argument that names the plugin is absolute. The finding-path mapping is checked too,
because absolute targets make the scanners report absolute paths.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import cpv_skill_scanner as css  # noqa: E402
import cpv_snyk_agent_scanner as sas  # noqa: E402


def test_modules_come_from_this_tree() -> None:
    """The scanners under test are the ones next to this test file, not another checkout."""
    assert Path(css.__file__).resolve().parent == REPO_ROOT / "scripts"
    assert Path(sas.__file__).resolve().parent == REPO_ROOT / "scripts"


def _inside(child: str, parent: Path) -> bool:
    c = os.path.realpath(child)
    p = os.path.realpath(parent)
    return c == p or c.startswith(p + os.sep)


def _make_plugin(tmp_path: Path) -> Path:
    plugin = tmp_path / "plug"
    (plugin / "skills" / "s").mkdir(parents=True)
    (plugin / "skills" / "s" / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n", encoding="utf-8")
    (plugin / "commands").mkdir()
    (plugin / "commands" / "c.md").write_text("# c\n", encoding="utf-8")
    return plugin


def _check_launch(argv: list[str], launch_cwd: str, plugin: Path) -> None:
    # launch_cwd is the cwd the child gets: the one passed, else ours (inside the plugin).
    # Its existence is checked by the caller at launch time, while the temp dir still exists.
    assert not _inside(launch_cwd, plugin), f"launch cwd {launch_cwd} is inside the scanned plugin"
    assert "." not in argv
    assert "skills" not in argv
    # An argument names the plugin when it is an absolute path inside it, or a relative
    # path that exists under it (".", "skills", ...): those break once the cwd moves.
    plugin_args = [
        a
        for a in argv
        if not a.startswith("-") and (_inside(a, plugin) if os.path.isabs(a) else (plugin / a).exists())
    ]
    assert plugin_args, f"no argument names the plugin: {argv}"
    for arg in plugin_args:
        assert os.path.isabs(arg), f"relative plugin path in argv: {arg}"


# ---------------------------------------------------------------------------
# Cisco skill-scanner
# ---------------------------------------------------------------------------


class _FakePopen:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def __init__(self, args: list[str], **kwargs: Any) -> None:
        self.args = args
        self.pid = 999999
        self.returncode = 0
        cwd = kwargs.get("cwd")
        launch_cwd = str(cwd) if cwd is not None else os.getcwd()
        # Record the cwd and whether it exists while the "process" runs (a temp cwd is gone later).
        type(self).calls.append(
            (list(args), {**kwargs, "_cwd_at_launch": launch_cwd, "_cwd_exists": os.path.isdir(launch_cwd)})
        )

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        return "", ""


def _run_cisco(monkeypatch: pytest.MonkeyPatch, plugin: Path) -> tuple[list[str], Any]:
    _FakePopen.calls = []
    monkeypatch.setattr(css, "is_uvx_available", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/bin/uvx" if name == "uvx" else None)
    monkeypatch.setattr(css.subprocess, "Popen", _FakePopen)
    monkeypatch.chdir(plugin)
    css.run_cisco_scan(Path("."))
    assert len(_FakePopen.calls) == 1
    argv, kwargs = _FakePopen.calls[0]
    return argv, kwargs


def _cisco_check(argv: list[str], kwargs: dict[str, Any], plugin: Path) -> None:
    # _cwd_at_launch is the cwd the child would get (os.getcwd() at launch when none was passed).
    assert kwargs["_cwd_exists"] is True
    _check_launch(argv, kwargs["_cwd_at_launch"], plugin)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX guard branch")
def test_cisco_guarded_launch_cwd_outside_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(tmp_path)
    assert css._ORPHAN_GUARD.is_file()
    argv, kwargs = _run_cisco(monkeypatch, plugin)
    _cisco_check(argv, kwargs, plugin)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX unguarded branch")
def test_cisco_unguarded_launch_cwd_outside_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(tmp_path)
    monkeypatch.setattr(css, "_ORPHAN_GUARD", tmp_path / "missing-guard.py")
    argv, kwargs = _run_cisco(monkeypatch, plugin)
    _cisco_check(argv, kwargs, plugin)


def test_cisco_windows_launch_cwd_outside_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(tmp_path)
    monkeypatch.setattr(css.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(css.sys, "platform", "win32")
    argv, kwargs = _run_cisco(monkeypatch, plugin)
    monkeypatch.undo()
    _cisco_check(argv, kwargs, plugin)


def test_cisco_refuses_temp_dir_inside_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A TMPDIR inside the plugin would put the launch cwd there: the scan is skipped, never started."""
    plugin = _make_plugin(tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(plugin))
    made: list[Any] = []
    monkeypatch.setattr(tempfile, "mkdtemp", lambda *a, **k: made.append(a) or (_ for _ in ()).throw(AssertionError("mkdtemp")))
    _FakePopen.calls = []
    monkeypatch.setattr(css, "is_uvx_available", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/bin/uvx" if name == "uvx" else None)
    monkeypatch.setattr(css.subprocess, "Popen", _FakePopen)
    result = css.run_cisco_scan(plugin)
    assert made == [], "a temp dir was created inside the target"
    assert _FakePopen.calls == []
    assert result.invoked is False
    assert result.skipped_reason


def test_cisco_absolute_finding_maps_back_with_relative_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(tmp_path)
    monkeypatch.chdir(plugin)
    abs_file = os.path.join(os.path.abspath("."), "skills", "s", "SKILL.md")
    finding = css.CiscoFinding(
        severity="major", rule_id="r", message="m", file_path=abs_file, line_number=3, raw={}
    )
    result = css.CiscoScanResult(
        invoked=True, findings=(finding,), skipped_reason="", raw_stdout="", raw_stderr="", exit_code=0
    )
    seen: list[str] = []

    class _Report:
        def major(self, _msg: str, file: str, _line: int | None) -> None:
            seen.append(file)

    css.report_findings(result, Path("."), _Report())
    assert seen == [os.path.join("skills", "s", "SKILL.md")]


# ---------------------------------------------------------------------------
# Snyk Agent Scan
# ---------------------------------------------------------------------------


def _patch_snyk(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[list[str], dict[str, Any]]], stdout: str) -> None:
    monkeypatch.setenv("SNYK_TOKEN", "dummy")
    monkeypatch.setattr(sas.shutil, "which", lambda name: "/fake/bin/uvx" if name == "uvx" else None)

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        cwd = kwargs.get("cwd")
        launch_cwd = str(cwd) if cwd is not None else os.getcwd()
        # The temp cwd is gone after return, so check it exists now.
        calls.append((list(cmd), {**kwargs, "_cwd_exists": os.path.isdir(launch_cwd), "_cwd": launch_cwd}))

        class C:
            returncode = 0
            stderr = ""

        C.stdout = stdout
        return C()

    monkeypatch.setattr(sas.subprocess, "run", fake_run)


def test_snyk_launch_cwd_outside_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(tmp_path)
    calls: list[tuple[list[str], dict[str, Any]]] = []
    _patch_snyk(monkeypatch, calls, "{}")
    monkeypatch.chdir(plugin)
    sas.run_snyk_agent_scan(Path("."))
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert kwargs["_cwd_exists"] is True
    _check_launch(argv, kwargs["_cwd"], plugin)
    targets = argv[argv.index("--skills") + 1 :]
    assert targets and all(os.path.isabs(t) for t in targets), targets


def test_snyk_refuses_temp_dir_inside_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(tmp_path)
    calls: list[tuple[list[str], dict[str, Any]]] = []
    _patch_snyk(monkeypatch, calls, "{}")
    monkeypatch.setattr(tempfile, "tempdir", str(plugin))
    made: list[Any] = []
    monkeypatch.setattr(tempfile, "mkdtemp", lambda *a, **k: made.append(a) or (_ for _ in ()).throw(AssertionError("mkdtemp")))
    result = sas.run_snyk_agent_scan(plugin)
    assert made == [], "a temp dir (staging or cwd) was created inside the target"
    assert calls == []
    assert "temp dir is inside the scanned plugin" in result.skipped_reason
    assert result.invoked is False
    assert result.skipped_reason


def test_snyk_absolute_finding_maps_back_with_relative_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _make_plugin(tmp_path)
    monkeypatch.chdir(plugin)
    skill_dir = os.path.join(os.path.abspath("."), "skills", "s")
    payload = (
        '{"%s": {"path": "%s", "servers": [{"server": {"path": "%s", "type": "skill"}}], '
        '"issues": [{"code": "W001", "message": "m", "reference": [0, 0]}]}}'
    ) % (skill_dir, skill_dir, skill_dir)
    calls: list[tuple[list[str], dict[str, Any]]] = []
    _patch_snyk(monkeypatch, calls, payload)
    result = sas.run_snyk_agent_scan(Path("."))
    assert result.invoked is True
    assert len(result.findings) == 1
    rel, kind = sas.resolve_component(result.findings[0], Path("."), result.staging_manifest)
    assert (rel, kind) == (os.path.join("skills", "s"), "skill")


# ---------------------------------------------------------------------------
# Finding paths: a plugin named through a symlink
# ---------------------------------------------------------------------------


def _symlinked_plugin(tmp_path: Path) -> tuple[Path, Path]:
    plugin = _make_plugin(tmp_path)
    link = tmp_path / "link-to-plug"
    link.symlink_to(plugin, target_is_directory=True)
    return plugin, link


@pytest.mark.parametrize("module", [css, sas], ids=["cisco", "snyk"])
def test_relativise_maps_real_path_through_symlinked_root(module: Any, tmp_path: Path) -> None:
    """Caller names the plugin through a symlink, the scanner reports the real path: no host path leaks."""
    plugin, link = _symlinked_plugin(tmp_path)
    real_file = os.path.join(os.path.realpath(plugin), "skills", "s", "SKILL.md")
    assert module._relativise(real_file, link) == os.path.join("skills", "s", "SKILL.md")


@pytest.mark.parametrize("module", [css, sas], ids=["cisco", "snyk"])
def test_relativise_maps_symlinked_path_to_real_root(module: Any, tmp_path: Path) -> None:
    plugin, link = _symlinked_plugin(tmp_path)
    link_file = os.path.join(str(link), "skills", "s", "SKILL.md")
    assert module._relativise(link_file, Path(os.path.realpath(plugin))) == os.path.join("skills", "s", "SKILL.md")


@pytest.mark.parametrize("module", [css, sas], ids=["cisco", "snyk"])
def test_relativise_keeps_outside_path_and_never_climbs(module: Any, tmp_path: Path) -> None:
    """Control: a path outside the plugin is returned unchanged, never as a ../ path."""
    _plugin, link = _symlinked_plugin(tmp_path)
    outside = tmp_path / "elsewhere.md"
    outside.write_text("x", encoding="utf-8")
    assert module._relativise(str(outside), link) == str(outside)
    assert module._relativise(os.path.join(str(link), "skills"), link) == "skills"


# ---------------------------------------------------------------------------
# Docs: CPV scripts run through uvx in the canonical form, never `uv run`
# ---------------------------------------------------------------------------
# Measured on uv 0.13.9 with VIRTUAL_ENV unset: `uv run` executes an interpreter planted in
# the cwd's .venv, even with --isolated --no-project --no-config; uvx does not, and was
# measured ignoring a planted uv.toml and .python-version. So a `uv run` command started while
# the cwd is inside an untrusted plugin runs that plugin's interpreter. Every doc command
# that runs a CPV script must therefore use the canonical form below: --python pins the project
# floor (requires-python >=3.12) and --with pathspec keeps the real .gitignore matcher (without
# it CPV silently falls back to a different one).
# The script path must be absolute ("${CLAUDE_PLUGIN_ROOT}/scripts/<name>.py"): a relative
# scripts/<name>.py resolves against the session folder, so inside a hostile plugin it runs
# the plugin's own file of that name. A relative path is right only for a script CPV writes
# into the user's own repository (_USER_REPO_SCRIPTS), run there as `uv run python scripts/...`.
# A uvx command that runs a CPV entry point (cpv-*) must name its source with --from (the CPV
# GitHub repository).
# `uv run --script` (PEP 723 hook templates for the user's own plugin) is not a CPV run.
CANONICAL_UVX = "uvx --python '>=3.12' --with pyyaml --with pathspec"
CPV_GIT_SOURCE = "git+https://github.com/Emasoft/claude-plugins-validation"
_OPTS = r"(?:\s+(?:--(?:with|python)[ =][^\s`\\]+|--[\w-]+))*"
_LAUNCH = re.compile(r"(uv run|uvx)(" + _OPTS + r")(\s+python[0-9.]*)?(?=\s|`|$)(\s*)(\S*)")
_CPV_SCRIPT = re.compile(r"(\$\{?CLAUDE_PLUGIN_ROOT\}?/|^)scripts/([\w.-]+\.py|<[\w-]+>(?:\.py)?)")
# A relative scripts/<name>.py inside a command (python, uv run or uvx on the same line), also
# spelled ./scripts/ or ../scripts/. The lookbehind skips "${CLAUDE_PLUGIN_ROOT}/scripts/..."
# and any other rooted path.
_RELATIVE_SCRIPT = re.compile(
    r"\b(?:python[0-9.]*|uv run|uvx)\b[^`|;&\n]*?(?<![\w/.${}-])[\"']?(?:\.{1,2}/)*scripts/([\w.-]+\.py)"
)
_UVX = re.compile(r"\buvx\b([^`|;&\n]*)")
# uvx options that take a value (the value is not the command to run).
_UVX_VALUE_OPTS = frozenset(
    {"--from", "--with", "--with-editable", "--with-requirements", "--python", "-p", "--index", "--index-url",
     "--extra-index-url", "--default-index", "--constraints", "--overrides", "--env-file", "--directory",
     "--cache-dir", "--config-file"}
)
_CPV_DISTRIBUTIONS = frozenset({"claude-plugins-validation", "complete-plugin-validation"})
# `python -c` / `python -m` put the working folder on sys.path, so a planted module there runs.
_INLINE_PY = re.compile(r"(?:uv run|uvx)\b[^`|;&]*?\bpython[0-9.]*\s+(?:-\w*\s+)*-[cm]\b")
_DOC_AREAS = ("agents", "commands", "references", "skills")
# Scripts CPV writes into the user's own repository: generate_plugin_repo.py (its file list),
# standardize_plugin.STANDARD_FILES, generate_marketplace_repo.py and the
# setup_marketplace_automation templates. A relative path to one of these runs the user's
# own file in the user's own repository.
_USER_REPO_SCRIPTS = frozenset(
    {
        "publish.py",
        "cpv_network_resilience.py",
        "setup-hooks.py",
        "render_readme_table.py",
        "sync_marketplace_versions.py",
        "update_catalog.py",
    }
)
# Docs that tell the user to save their own copy of a script whose name CPV also uses.
_USER_REPO_DOC_SCRIPTS: dict[str, frozenset[str]] = {
    "skills/cpv-setup-plugin-repo/references/plugin-hooks-and-scripts.md": frozenset({"setup_git_hooks.py"}),
    "skills/cpv-setup-plugin-repo/references/plugin-repo-templates.md": frozenset({"setup_git_hooks.py"}),
}


def _cpv_script_names() -> frozenset[str]:
    return frozenset(p.name for p in (REPO_ROOT / "scripts").glob("*.py"))


def _is_cpv_script(name: str, names: frozenset[str], user_names: frozenset[str]) -> bool:
    return name in names and name not in _USER_REPO_SCRIPTS and name not in user_names


def _is_cpv_launch(match: re.Match[str], names: frozenset[str], user_names: frozenset[str] = frozenset()) -> bool:
    _launcher, opts, python, _ws, target = match.groups()
    if "--script" in opts:
        return False
    bare = target.strip("`\"'\\,;()")
    hit = _CPV_SCRIPT.search(bare)
    if hit:
        rooted, name = hit.group(1), hit.group(2)
        if name.startswith("<"):
            # A placeholder under $CLAUDE_PLUGIN_ROOT/scripts/ always names a CPV script; a relative
            # one (scripts/<script>.py) does when run the CPV way (--with pyyaml).
            return bool(rooted) or "--with pyyaml" in opts
        if rooted:
            return name in names
        return _is_cpv_script(name, names, user_names)
    if re.search(r"\$\{?LAUNCHER\}?", bare) or "remote_validation.py" in bare:
        return True
    if bare in ("$VALIDATOR", "$MARKETPLACE_VALIDATOR"):
        return True
    # The prose idiom "use `<launcher> --with pyyaml python`" prescribes how to run CPV scripts.
    return bool(python) and "--with pyyaml" in opts and (target == "" or target.startswith("`"))


def _is_canonical(match: re.Match[str]) -> bool:
    launcher, opts = match.group(1), " ".join(match.group(2).split())
    return launcher == "uvx" and opts.startswith(CANONICAL_UVX[len("uvx ") :])


def _bad_cpv_launches(text: str, names: frozenset[str], user_names: frozenset[str] = frozenset()) -> list[str]:
    return [
        m.group(0)
        for m in _LAUNCH.finditer(text)
        if _is_cpv_launch(m, names, user_names) and not _is_canonical(m)
    ]


def _relative_cpv_scripts(text: str, names: frozenset[str], user_names: frozenset[str] = frozenset()) -> list[str]:
    """Commands that name a CPV script by a relative scripts/ path (resolved against the cwd)."""
    return [m.group(0) for m in _RELATIVE_SCRIPT.finditer(text) if _is_cpv_script(m.group(1), names, user_names)]


def _uvx_cpv_without_source(text: str) -> list[str]:
    """uvx commands that run a CPV entry point (cpv-*) without --from naming the CPV repository."""
    out: list[str] = []
    for m in _UVX.finditer(text):
        tokens = m.group(1).split()
        source = ""
        command = ""
        i = 0
        while i < len(tokens):
            tok = tokens[i].strip("\"'")
            if tok.startswith("--from="):
                source = tok[len("--from=") :].strip("\"'")
            elif tok in _UVX_VALUE_OPTS:
                if tok == "--from" and i + 1 < len(tokens):
                    source = tokens[i + 1].strip("\"'")
                i += 1
            elif not tok.startswith("-"):
                command = tok
                break
            i += 1
        name = command.split("@", 1)[0]
        if not (name.startswith("cpv-") or name in _CPV_DISTRIBUTIONS):
            continue
        if not (source == CPV_GIT_SOURCE or source.startswith(CPV_GIT_SOURCE + "@")):
            out.append(m.group(0).strip())
    return out


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """Join backslash-continued lines, so a command split after `uv run ... \\` is seen whole."""
    out: list[tuple[int, str]] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        start, joined = i + 1, lines[i]
        while joined.rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            joined = joined.rstrip()[:-1].rstrip() + " " + lines[i].lstrip()
        out.append((start, joined))
        i += 1
    return out


def _problems(line: str, names: frozenset[str], user_names: frozenset[str] = frozenset()) -> list[str]:
    return (
        _bad_cpv_launches(line, names, user_names)
        + _relative_cpv_scripts(line, names, user_names)
        + _uvx_cpv_without_source(line)
    )


def _flags(text: str, names: frozenset[str], user_names: frozenset[str] = frozenset()) -> bool:
    return any(_problems(line, names, user_names) for _n, line in _logical_lines(text))


def test_cpv_launch_classifier_controls() -> None:
    names = frozenset(
        {
            "validate_plugin.py",
            "cpv_fix_ledger.py",
            "publish.py",
            "cpv_batch_planner.py",
            "validate_marketplace.py",
            "setup_git_hooks.py",
            "remote_validation.py",
        }
    )
    canon = CANONICAL_UVX
    root = '"${CLAUDE_PLUGIN_ROOT}/scripts/'
    bad = [
        'uv run --with pyyaml python "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py" .',
        'uv run "${CLAUDE_PLUGIN_ROOT}/scripts/cpv_fix_ledger.py" build \\',
        "uv run --isolated --no-project --no-config python \"$CLAUDE_PLUGIN_ROOT/scripts/validate_plugin.py\"",
        "uv run python scripts/validate_plugin.py . --strict",
        'uv run --with pyyaml python "$LAUNCHER" plugin .',
        "Always prefix CPV scripts with `uv run --with pyyaml python`.",
        'uv run --with pyyaml python "${CLAUDE_PLUGIN_ROOT}/scripts/<script>.py" <args>',
        'X="$(whoami)" uv run --with pyyaml \\\n    python "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py" .',
        'uv run python "${CLAUDE_PLUGIN_ROOT}/scripts/publish.py" --patch',
        'uvx --with pyyaml python "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py" .',
        "Always prefix CPV scripts with `uvx --with pyyaml python`.",
        'uvx --python \'>=3.12\' --with pyyaml python "$LAUNCHER" plugin .',
        # (a) a relative path to a CPV script, even in the canonical uvx form or a bare python.
        canon + " python scripts/validate_plugin.py /path/to/plugin --strict",
        canon + " python scripts/cpv_fix_ledger.py build --json f.json",
        "python3 scripts/cpv_batch_planner.py /path/to/big-plugin --shard-size 30",
        "        run: python scripts/validate_marketplace.py .",
        "`python3 scripts/validate_plugin.py <path>`",
        "uv run python scripts/setup_git_hooks.py",
        # (b) uvx running a CPV entry point without --from naming the CPV repository.
        "uvx cpv-remote-validate plugin . --strict",
        "`uvx cpv-remote-validate standardize . --fix`",
        "uvx --with pyyaml cpv-remote-validate plugin .",
        "uvx --python 3.12 --with pyyaml cpv-validate /path/to/plugin",
        "uvx claude-plugins-validation cpv-validate-marketplace .",
        "uvx --from claude-plugins-validation cpv-remote-validate plugin .",
        "uvx --from git+https://github.com/someone-else/claude-plugins-validation cpv-remote-validate plugin .",
        "uvx \\\n    cpv-remote-validate plugin /path/to/plugin",
        # (a) the ./ and ../ spellings are relative to the cwd too.
        "python3 ./scripts/validate_plugin.py .",
        canon + ' python "./scripts/cpv_fix_ledger.py" build',
        "uv run python ../scripts/cpv_batch_planner.py /p",
    ]
    good = [
        'uv run --quiet --script "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py"',
        'uv run --with pycozo "${CLAUDE_PLUGIN_ROOT}/scripts/foo.py"',
        "uv run python scripts/publish.py --patch",
        "uv run python scripts/render_readme_table.py",
        "python3 scripts/render_readme_table.py --check",
        "        run: python scripts/sync_marketplace_versions.py",
        'echo "" | uv run python git-hooks/pre-push',
        "uv run pytest tests/",
        "MUST use `uv run scripts/<name>.py <args>`",
        canon + ' python "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py" .',
        canon + ' --with mcp python "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py" .',
        'X="$(whoami)" ' + canon + ' \\\n    python "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py" .',
        "Always prefix CPV scripts with `" + canon + " python`.",
        canon + " python " + root + 'remote_validation.py" plugin /path/to/plugin --strict',
        canon + " python " + root + 'cpv_batch_planner.py" /path/to/big-plugin',
        "uvx --from " + CPV_GIT_SOURCE + " --with pyyaml cpv-remote-validate plugin . --strict",
        "uvx --from " + CPV_GIT_SOURCE + " --with pyyaml \\\n    cpv-remote-validate plugin /path/to/plugin",
        "uvx --from=" + CPV_GIT_SOURCE + "@v5.33.1 cpv-validate /path/to/plugin",
        "uvx ruff check .",
        "uvx --from git+https://github.com/astral-sh/ruff ruff check",
        "bash ./scripts/run.sh",
        'uv run python "$CPV_DIR/scripts/validate_plugin.py" .',
    ]
    for text in bad:
        assert _flags(text, names), text
    for text in good:
        assert not _flags(text, names), text
    # In a doc that tells the user to save their own scripts/setup_git_hooks.py, the relative
    # path runs the user's file; anywhere else it names CPV's script.
    user = frozenset({"setup_git_hooks.py"})
    assert not _flags("uv run python scripts/setup_git_hooks.py", names, user)
    assert _flags("uv run python scripts/validate_plugin.py . --strict", names, user)
    assert _flags('uv run python "${CLAUDE_PLUGIN_ROOT}/scripts/validate_plugin.py"', names, user)
    assert _flags('uv run python "${CLAUDE_PLUGIN_ROOT}/scripts/<script>" <args>', names)
    assert _INLINE_PY.search('$(uv run python -c "import getpass")')
    assert _INLINE_PY.search("uvx --python '>=3.12' --with pyyaml python -I -c 'x'")
    assert not _INLINE_PY.search("uvx --python '>=3.12' --with pyyaml python -I - <<PY")


def test_docs_run_cpv_scripts_with_canonical_uvx() -> None:
    names = _cpv_script_names()
    assert "validate_plugin.py" in names
    docs = [REPO_ROOT / "README.md"]
    for area in _DOC_AREAS:
        docs.extend(sorted((REPO_ROOT / area).rglob("*.md")))
    left: list[str] = []
    inline: list[str] = []
    for doc in docs:
        rel = doc.relative_to(REPO_ROOT).as_posix()
        user_names = _USER_REPO_DOC_SCRIPTS.get(rel, frozenset())
        for number, line in _logical_lines(doc.read_text(encoding="utf-8")):
            for hit in _problems(line, names, user_names):
                left.append(f"{rel}:{number}: {hit}")
            # `-m pytest` runs the user's own test suite in the user's own repo: not CPV code.
            for m in _INLINE_PY.finditer(line):
                if not line[m.end() - 2 :].startswith("-m pytest"):
                    inline.append(f"{rel}:{number}: {m.group(0)}")
    assert not left, (
        f"CPV scripts not run as `{CANONICAL_UVX} python \"${{CLAUDE_PLUGIN_ROOT}}/scripts/<name>.py\"`, "
        f"or uvx cpv-* without `--from {CPV_GIT_SOURCE}`:\n" + "\n".join(left)
    )
    assert not inline, "uv run/uvx with python -c/-m (imports from the cwd):\n" + "\n".join(inline)


def test_validate_plugin_recommendations_name_the_cpv_source() -> None:
    """The upgrade recommendation in validate_plugin.py is a command users copy: it must use --from."""
    source = (REPO_ROOT / "scripts" / "validate_plugin.py").read_text(encoding="utf-8")
    # Join implicitly concatenated string literals split over lines ("...uvx " "cpv-...").
    joined = re.sub(r"\"\s*\n\s*(?:f|r|rf|fr)?\"", "", source)
    bad = [hit for _n, line in _logical_lines(joined) for hit in _uvx_cpv_without_source(line)]
    assert not bad, "uvx cpv-* without --from in validate_plugin.py:\n" + "\n".join(bad)


# ---------------------------------------------------------------------------
# Docs: every mention of a CPV script is rooted at the plugin, never a bare scripts/<name>.py
# ---------------------------------------------------------------------------
# An agent that follows prose such as "run `scripts/cpv_fix_loop_state.py`" while its working
# folder is inside an untrusted plugin runs THAT plugin's file of the same name. So agents/,
# commands/ and skills/ spell every CPV script "${CLAUDE_PLUGIN_ROOT}/scripts/<name>.py", even in
# a pure citation. publish.py is excluded: CPV does not ship it to targets, so a bare
# scripts/publish.py is always the target plugin's own file.
_PROSE_AREAS = ("agents", "commands", "skills")
# Also the ./ and ../ spellings, which resolve against the working folder just the same.
_BARE_SCRIPT = re.compile(r"(?<![\w/.${}-])(?:\.{1,2}/)*scripts/(\w+\.py)")
# Lines that name a file of the TARGET plugin (a file CPV tells the user to create, list or
# check in their own repository): (path under the repo root, substring of that line).
_TARGET_FILE_LINES: tuple[tuple[str, str], ...] = (
    ("skills/cpv-setup-plugin-repo/references/plugin-hooks-and-scripts.md", "Save as `scripts/setup_git_hooks.py`"),
    ("skills/cpv-setup-plugin-repo/references/plugin-hooks-and-scripts.md", "into scripts/publish.py and scripts/setup_git_hooks.py"),
    ("skills/cpv-setup-plugin-repo/references/plugin-hooks-and-scripts.md", "uv run python scripts/setup_git_hooks.py"),
    ("skills/cpv-setup-plugin-repo/references/plugin-repo-templates.md", "uv run python scripts/setup_git_hooks.py"),
    ("skills/cpv-setup-plugin-repo/references/plugin-workflows.md", "to vendor scripts/validate_plugin.py"),
    ("skills/cpv-setup-plugin-repo/SKILL.md", "plugins do NOT vendor `scripts/validate_plugin.py`"),
    ("skills/cpv-fix-validation/references/pipeline-migration.md", "scripts/cpv_network_resilience.py"),
    ("skills/cpv-fix-validation/references/pipeline-migration.md", "| `scripts/bump_version.py` "),
    ("skills/cpv-fix-validation/references/pipeline-migration.md", "`scripts/validate_plugin.py` which already invokes"),
    ("skills/cpv-migrate-marketplace-architecture/references/layout-a-migration.md", "scripts/validate_plugin.py symlinks"),
    ("skills/cpv-plugin-validation-skill/references/validation-checklist.md", "thin wrapper calling scripts/validate_plugin.py"),
    ("skills/cpv-plugin-validation-skill/references/validation-procedures.md", "delegates to scripts/validate_plugin.py"),
)


def _bare_cpv_script_mentions(root: Path, names: frozenset[str]) -> list[str]:
    """Every bare relative scripts/<name>.py naming a CPV script in agents/, commands/, skills/."""
    allowed: dict[str, list[str]] = {}
    for rel, substring in _TARGET_FILE_LINES:
        allowed.setdefault(rel, []).append(substring)
    out: list[str] = []
    for area in _PROSE_AREAS:
        for doc in sorted((root / area).rglob("*.md")):
            rel = doc.relative_to(root).as_posix()
            for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
                hits = [m.group(1) for m in _BARE_SCRIPT.finditer(line) if m.group(1) in names]
                # An allowlisted line excuses only the script its entry names, so a second,
                # different bare mention added to the same line still fails.
                excused = [s for s in allowed.get(rel, ()) if s in line]
                left = [name for name in hits if not any(f"scripts/{name}" in s for s in excused)]
                out.extend(f"{rel}:{number}: scripts/{name}" for name in left)
    return out


def test_prose_names_cpv_scripts_by_plugin_root() -> None:
    names = _cpv_script_names() - {"publish.py"}
    assert "cpv_fix_loop_state.py" in names
    left = _bare_cpv_script_mentions(REPO_ROOT, names)
    assert not left, "bare scripts/<name>.py (use ${CLAUDE_PLUGIN_ROOT}/scripts/<name>.py):\n" + "\n".join(left)
    # Each allowlist entry still matches a line, so a stale entry cannot hide a future mention.
    for rel, substring in _TARGET_FILE_LINES:
        assert substring in (REPO_ROOT / rel).read_text(encoding="utf-8"), (rel, substring)
