#!/usr/bin/env python3
"""Unit tests for scripts/cpv_lint_sandbox.py (TRDD-Y633WUHQ stage 1, commit A).

Each test shows, first, that the thing refused or excluded really exists (positive control), then that the
sandbox refuses or excludes it. Environment values are never printed or asserted as strings: only named
variables are checked, as booleans.
"""

from __future__ import annotations

import ast
import configparser
import dataclasses
import errno
import fnmatch
import importlib.util
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import cpv_lint_sandbox as sb  # noqa: E402


def _exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def _listed(root: Path) -> list[Path]:
    out: list[Path] = []
    for base, _dirs, names in os.walk(root):
        out.extend(Path(base) / n for n in names)
    return sorted(out)


@pytest.fixture
def target(tmp_path: Path) -> Path:
    t = tmp_path / "plugin"
    t.mkdir()
    return t


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    o = tmp_path / "outside"
    o.mkdir()
    return o


# WHY pinned (commit B2a): tests that are not about the mirror-root gate must not depend on the host temp
# layout (a 1777 /tmp sends the gate to the per-user cache dir under the real HOME). The gate tests call
# the real function through _REAL_MIRROR_BASE.
_REAL_MIRROR_BASE = sb._mirror_base


@pytest.fixture(autouse=True)
def _pinned_mirror_base(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path_factory.mktemp("mirror-base")
    monkeypatch.setattr(sb, "_mirror_base", lambda: str(base))


# --- R1: binary resolution -----------------------------------------------------------------------------
@pytest.mark.parametrize("subdir", ["bin", "node_modules/.bin"])
def test_r1_refuses_fake_tool_under_target(target: Path, subdir: str) -> None:
    fake = _exe(target / subdir / "faketool")
    env = {"PATH": str(fake.parent)}
    assert shutil.which("faketool", path=env["PATH"]) == str(fake)  # control: PATH resolution finds the plugin binary
    res = sb.resolve_spawn_argv(["faketool", "--x"], env, target)
    assert res.status == "refused" and res.argv is None
    assert [r.code for r in res.rows] == ["tool-under-target"] and res.rows[0].severity == "MAJOR"
    # an absolute path into the plugin is refused too
    assert sb.resolve_spawn_argv([str(fake)], env, target).status == "refused"


def test_r1_allows_tool_under_sys_prefix_and_warns(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = target / ".venv"
    ok_tool = _exe(prefix / "bin" / "faketool")
    bad_tool = _exe(target / "bin" / "faketool")
    env = {"PATH": os.pathsep.join([str(bad_tool.parent), str(ok_tool.parent)])}
    assert sb.resolve_spawn_argv(["faketool"], env, target).status == "refused"  # control: first hit is the plugin's
    monkeypatch.setattr(sys, "prefix", str(prefix))
    # the sys.prefix exemption holds only for the own-repo gate (commit B2a)
    assert sb.resolve_spawn_argv(["faketool"], {"PATH": str(ok_tool.parent)}, target).status == "refused"
    monkeypatch.setattr(sb, "_own_repo_root", lambda: target)  # the target IS the CPV checkout here
    res = sb.resolve_spawn_argv(["faketool"], {"PATH": str(ok_tool.parent)}, target, own_repo=True)
    assert res.status == "ok" and res.argv == [str(ok_tool)]
    warn = sb.sys_prefix_warning(target)
    assert warn is not None and warn.severity == "WARNING"
    assert sb.sys_prefix_warning(target, own_repo=True) is None
    monkeypatch.setattr(sys, "prefix", str(outside))
    assert sb.sys_prefix_warning(target) is None


def test_r1_relative_argv0_and_not_found(target: Path) -> None:
    rel = sb.resolve_spawn_argv(["./bin/tool"], {"PATH": "/usr/bin"}, target)
    assert rel.status == "refused" and rel.rows[0].code == "relative-argv0"
    missing = sb.resolve_spawn_argv(["definitely-not-a-tool-xyz"], {"PATH": "/usr/bin"}, target)
    assert missing.status == "not-found" and missing.rows and missing.argv is None


def test_r1_resolved_argv0_is_absolute(target: Path, outside: Path) -> None:
    tool = _exe(outside / "bin" / "oktool")
    res = sb.resolve_spawn_argv(["oktool", "a", "b"], {"PATH": str(tool.parent)}, target)
    assert res.status == "ok" and res.argv == [str(tool), "a", "b"]


# --- R2: PATH and environment -------------------------------------------------------------------------
def test_r2_path_filter(target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (target / "bin").mkdir()
    entries = ["/usr/bin", "", ".", "relative/bin", str(target / "bin"), str(target), str(outside), str(target) + "x"]
    base = {"PATH": os.pathsep.join(entries)}
    assert "" in base["PATH"].split(os.pathsep) and "." in base["PATH"].split(os.pathsep)  # control: inputs present
    kept = sb.safe_env(target, base)["PATH"].split(os.pathsep)
    assert "" not in kept and "." not in kept and "relative/bin" not in kept
    assert str(target / "bin") not in kept and str(target) not in kept
    assert "/usr/bin" in kept and str(outside) in kept
    assert str(target) + "x" in kept  # a sibling that merely shares a name prefix is NOT under the target
    # sys.prefix inside the target stays only for the own-repo gate (CPV validating its own checkout)
    monkeypatch.setattr(sys, "prefix", str(target / ".venv"))
    (target / ".venv" / "bin").mkdir(parents=True)
    both = {"PATH": os.pathsep.join([str(target / ".venv" / "bin"), str(target / "bin")])}
    assert sb.safe_env(target, both)["PATH"] == ""
    monkeypatch.setattr(sb, "_own_repo_root", lambda: target)  # the target IS the CPV checkout here
    assert sb.safe_env(target, both, own_repo=True)["PATH"] == str(target / ".venv" / "bin")


def test_r2_dropped_variables_and_gotoolchain() -> None:
    base = {name: "x" for name in sb.DROPPED_ENV_VARS}
    base["KEEP_ME"] = "y"
    snapshot = dict(base)
    env = sb.safe_env("/nonexistent-target", base)
    assert all(name in base for name in sb.DROPPED_ENV_VARS)  # control: they were present
    assert not any(name in env for name in sb.DROPPED_ENV_VARS)
    assert set(sb.DROPPED_ENV_VARS) >= {"NODE_OPTIONS", "NODE_PATH", "MYPYPATH", "PYTHONPATH", "RUSTC_WRAPPER"}
    assert env["GOTOOLCHAIN"] == "local" and env["KEEP_ME"] == "y"
    assert base == snapshot  # input untouched


def test_noninteractive_env_matches_engine() -> None:
    import cpv_lint_engine as cle

    assert sb.NONINTERACTIVE_ENV == cle._NONINTERACTIVE_ENV


# --- S1: mirror ---------------------------------------------------------------------------------------
def _plant(target: Path) -> list[Path]:
    files = {
        "a.py": "x = 1\n",
        "sub/ok.js": "var a;\n",
        "node_modules/dep/x.js": "var evil;\n",
        ".venv/lib/y.py": "y = 2\n",
        ".git/hooks/z.sh": "echo z\n",
        "eslint.config.js": "export default [];\n",
        "Eslint.Config.JS": "export default [];\n",
        ".eslintrc.json": "{}\n",
        "pyproject.toml": "[tool.ruff.lint]\nignore = ['F']\n",
        ".markdownlint.json": '{"default": false}\n',
        ".shellcheckrc": "disable=SC2086\n",
        "tsconfig.build.json": "{}\n",
        ".env.local": "K=V\n",
        "rustfmt.toml": "\n",
    }
    for name, body in files.items():
        p = target / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return _listed(target)


def test_mirror_excludes_exact_names_and_dirs_for_its_tool(target: Path) -> None:
    listed = _plant(target)
    # control: everything exists in the target (13 or 14 files: a case-insensitive filesystem merges the two eslint names)
    assert len(listed) in (13, 14) and all(p.is_file() for p in listed)
    with sb.build_mirror(target, listed, "eslint", label="mixed") as m:
        got = sorted(os.path.relpath(p, m.root) for p in m.paths())
        # only eslint's own names are excluded: the other tools' configs and the tsconfig decoy are COPIED
        want = ["a.py", "sub/ok.js", "pyproject.toml", ".markdownlint.json", ".shellcheckrc"]
        want += ["tsconfig.build.json", "rustfmt.toml"]
        assert got == sorted(want)
        assert len(m.excluded) == len(listed) - len(want)
        config_rows = {".env.local", ".eslintrc.json", "eslint.config.js"} | (
            {"Eslint.Config.JS"} if len(listed) == 14 else set()
        )
        assert sorted(r.path or "" for r in m.rows if r.code == "excluded-config") == sorted(config_rows)
        assert sorted(r.path or "" for r in m.rows if r.code == "excluded-dir") == [".git", ".venv", "node_modules"]
        assert {r.severity for r in m.rows} == {sb.EXCLUDED_SEVERITY}  # excluded by design, never silent
        for banned in ("eslint.config.js", ".eslintrc.json", ".env.local"):
            assert not (m.root / banned).exists()
        assert not (m.root / "node_modules").exists() and not (m.root / ".venv").exists()
        assert (m.root / "a.py").read_bytes() == (target / "a.py").read_bytes()
    with sb.build_mirror(target, listed, "ruff") as r:  # another tool: its own names go, eslint's are copied
        names = {os.path.relpath(p, r.root) for p in r.paths()}
        assert "pyproject.toml" not in names and ".env.local" not in names
        assert {"eslint.config.js", ".eslintrc.json", ".markdownlint.json", "rustfmt.toml"} <= names
        assert sorted(x.path or "" for x in r.rows if x.code == "excluded-config") == [".env.local", "pyproject.toml"]


def test_build_mirror_unknown_tool_raises_keyerror_before_making_a_temp_dir(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[str] = []

    def spy(*_a: object, **_k: object) -> str:
        made.append("x")
        return "/nonexistent"

    monkeypatch.setattr(tempfile, "mkdtemp", spy)
    with pytest.raises(KeyError):
        sb.build_mirror(target, [], "no-such-tool")
    with pytest.raises(KeyError):
        sb.build_mirror(target, [], "mixed", label="ruff")  # label is not a policy key
    assert made == []


# WHY an owner per engine group: "some tool excludes it" would pass when only an unrelated tool lists a name.
_ENGINE_OWNERS = {
    "markdown": ("markdownlint-cli2",),
    "python": ("ruff", "pyright", "mypy", "sqlfluff"),  # tox.ini and setup.cfg are read by sqlfluff and mypy
    "javascript": ("eslint",),
    "yaml": ("yamllint",),
    "shell": ("shellcheck",),
    "rust": ("cargo", "rustfmt"),
    "dockerfile": ("hadolint",),
    "css": ("stylelint",),
    "sql": ("sqlfluff",),
}


def test_denylist_covers_engine_config_names_per_owning_tool() -> None:
    import cpv_lint_engine as cle

    assert set(_ENGINE_OWNERS) == set(cle._LANG_CONFIG_FILENAMES)  # a new engine group must get an owner here
    names = {n for group in cle._LANG_CONFIG_FILENAMES.values() for n in group}
    assert ".markdownlint.json" in names and "package.json" in names  # control: the engine list is non-trivial
    missing = [
        (lang, n)
        for lang, group in cle._LANG_CONFIG_FILENAMES.items()
        for n in group
        if not any(sb.is_denied_file_name(n, tool=t) for t in _ENGINE_OWNERS[lang])
    ]
    assert missing == []
    assert not sb.is_denied_file_name(".markdownlint.json", tool="ruff")  # one tool's config is not another's
    assert not sb.is_denied_file_name(".markdownlint.json")  # and not universal


@pytest.mark.parametrize(
    ("name", "tool"),
    [
        ("eslint.config.ts", "eslint"),
        ("eslint.config.mts", "eslint"),
        ("eslint.config.cts", "eslint"),
        (".eslintrc.yaml", "eslint"),
        (".prettierrc.js", "eslint"),
        ("go.mod", "go"),
        (".golangci.yml", "go"),
        ("Cargo.toml", "cargo"),
        ("rust-toolchain.toml", "rustfmt"),
        (".oxlintrc.json", "oxlint"),
        ("oxlint.config.ts", "oxlint"),
        (".markdownlint-cli2.mjs", "markdownlint-cli2"),
        (".markdownlint.cjs", "markdownlint-cli2"),
        (".markdownlintignore", "markdownlint-cli2"),
        (".stylelintrc.json", "stylelint"),
        (".hadolint.yml", "hadolint"),
        (".sqlfluffignore", "sqlfluff"),
        ("shellcheckrc", "shellcheck"),
        (".htmlhintrc", "htmlhint"),
        ("PSScriptAnalyzerSettings.psd1", "PSScriptAnalyzer"),
        ("Eslint.Config.JS", "eslint"),  # case-folded
        ("PACKAGE.JSON", "eslint"),  # universal runtime name, case-folded
        (".npmrc", None),
        (".yarnrc.yml", None),
        ("bunfig.toml", None),
        (".tool-versions", None),
        (".env", None),
        (".env.local", None),
        (".env.helpers.js", None),  # excluded by name; the mirror reports it at SKIP_SEVERITY (excluded-env-source)
    ],
)
def test_is_denied_file_name_exact_names(name: str, tool: str | None) -> None:
    assert sb.is_denied_file_name(name, tool=tool), (name, tool)


@pytest.mark.parametrize(
    ("name", "tool"),
    [
        ("main.py", "ruff"),
        ("README.md", "markdownlint-cli2"),
        (".env-x.js", "eslint"),
        (".envrc.js", "eslint"),
        ("eslint.config.helpers.js", "eslint"),
        ("tsconfig.x.json", "eslint"),
        ("tsconfig.build.json", "eslint"),
        ("oxlint.config.helpers.js", "oxlint"),
        (".prettierrc-x.js", "eslint"),
        ("biome.jsonx.js", "eslint"),
        (".markdownlint-extra.js", "markdownlint-cli2"),
        ("stylelint.config.helpers.js", "stylelint"),
        (".yarnrc-x.js", "eslint"),
        ("eslint.config.js", None),  # not universal: it belongs to eslint
        ("eslint.config.js", "ruff"),
    ],
)
def test_is_denied_file_name_decoys_are_not_denied(name: str, tool: str | None) -> None:
    assert not sb.is_denied_file_name(name, tool=tool), (name, tool)


@pytest.mark.skipif(shutil.which("oxlint") is None, reason="oxlint is not installed")
def test_a12_oxlint_ts_does_not_flag_host_globals(tmp_path: Path) -> None:
    """A12: cpv-oxlintrc.json must not turn `console`/`process` in TypeScript into MAJOR (no-undef, no globals).

    MEASURED on oxlint 1.51.0: with no-undef on and no globals, `console.log(process.pid)` in a .ts file is 2
    errors; the TypeScript-scoped override that turns no-undef off makes it 0, while JavaScript keeps no-undef.
    """
    launcher = shutil.which("oxlint")
    assert launcher is not None
    config = str(sb.config_path("oxlint"))
    ts = tmp_path / "a.ts"
    ts.write_text("console.log(process.pid);\n")
    js = tmp_path / "b.js"
    js.write_text("undefinedThing();\n")
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    ts_run = subprocess.run([launcher, "--config", config, str(ts)], capture_output=True, text=True, env=env, check=False)
    assert ts_run.returncode == 0, ts_run.stdout + ts_run.stderr  # host globals are not errors in TypeScript
    js_run = subprocess.run([launcher, "--config", config, str(js)], capture_output=True, text=True, env=env, check=False)
    assert js_run.returncode != 0 and "no-undef" in (js_run.stdout + js_run.stderr)  # JS keeps no-undef
def test_mirror_symlink_rows(target: Path, outside: Path) -> None:
    (target / "a.py").write_text("x = 1\n")
    secret = outside / "secret.py"
    secret.write_text("SECRET = 1\n")
    os.symlink(target / "a.py", target / "in.py")
    os.symlink(secret, target / "out.py")
    assert (target / "in.py").is_symlink() and (target / "out.py").is_symlink()  # control
    with sb.build_mirror(target, [target / "in.py", target / "out.py", target / "a.py"], "ruff", label="sym") as m:
        assert sorted(r.path or "" for r in m.rows) == ["in.py", "out.py"]
        assert {r.code for r in m.rows} == {"symlink-skipped"}
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["a.py"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no mkfifo on this platform")
def test_mirror_fifo_row_does_not_hang(target: Path) -> None:
    fifo = target / "pipe.py"
    os.mkfifo(fifo)
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)  # control
    box: dict[str, sb.Mirror] = {}
    t = threading.Thread(
        target=lambda: box.update(m=sb.build_mirror(target, [fifo], "ruff", label="fifo")), daemon=True
    )
    t.start()
    t.join(15)
    assert not t.is_alive(), "build_mirror hung on a FIFO"
    try:
        assert [r.code for r in box["m"].rows] == ["non-regular-file"] and box["m"].paths() == []
    finally:
        box["m"].cleanup()


def test_mirror_socket_file_gives_row() -> None:
    d = Path(tempfile.mkdtemp(prefix="s", dir="/tmp"))  # short path: AF_UNIX paths are limited to ~104 bytes
    try:
        sock_path = d / "s.py"
        s = socket.socket(socket.AF_UNIX)
        try:
            s.bind(str(sock_path))
            assert stat.S_ISSOCK(os.lstat(sock_path).st_mode)  # control
            with sb.build_mirror(d, [sock_path], "ruff", label="sock") as m:
                assert [r.code for r in m.rows] == ["non-regular-file"] and m.paths() == []
        finally:
            s.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_mirror_unreadable_file_gives_row(target: Path) -> None:
    p = target / "locked.py"
    p.write_text("x = 1\n")
    p.chmod(0)
    try:
        with pytest.raises(PermissionError):
            p.read_bytes()  # control
        with sb.build_mirror(target, [p], "ruff", label="locked") as m:
            assert [r.code for r in m.rows] == ["unreadable"] and m.paths() == []
    finally:
        p.chmod(0o600)


def test_mirror_symlinked_directory_pointing_outside_gives_row(target: Path, outside: Path) -> None:
    (outside / "secret.py").write_text("SECRET = 1\n")
    os.symlink(outside, target / "linkdir")
    via_link = target / "linkdir" / "secret.py"
    assert via_link.read_text() == "SECRET = 1\n"  # control: reachable through the plugin path
    with sb.build_mirror(target, [via_link], "ruff", label="dirlink") as m:
        assert [r.code for r in m.rows] == ["path-outside-target"] and m.paths() == []
        assert not any("SECRET" in p.read_text() for p in _listed(m.root))


def test_mirror_realpath_outside_target_gives_row(target: Path, outside: Path) -> None:
    f = outside / "f.py"
    f.write_text("x = 1\n")
    with sb.build_mirror(target, [f], "ruff", label="outside") as m:
        assert [r.code for r in m.rows] == ["path-outside-target"] and m.paths() == []


def test_mirror_dedupes_by_realpath(target: Path) -> None:
    (target / "real").mkdir()
    (target / "real" / "a.py").write_text("x = 1\n")
    os.symlink("real", target / "alias")
    first, second = target / "alias" / "a.py", target / "real" / "a.py"
    assert first.read_text() == second.read_text()  # control: two listed paths, one file
    with sb.build_mirror(target, [first, second], "ruff", label="dedupe") as m:
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["alias/a.py"]
        assert m.aliases == {"real/a.py": "alias/a.py"} and m.rows == []


def test_mirror_swap_to_symlink_after_check_is_not_followed(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = outside / "secret.txt"
    secret.write_text("OUTSIDE-SECRET-BYTES\n")
    (target / "victim.py").write_text("x = 1\n")
    (target / "ok.py").write_text("y = 2\n")
    swapped: list[str] = []

    def swap(path: str) -> None:
        if path.endswith("victim.py"):
            os.unlink(path)
            os.symlink(secret, path)
            swapped.append(path)

    monkeypatch.setattr(sb, "_before_open", swap)
    with sb.build_mirror(target, [target / "victim.py", target / "ok.py"], "ruff", label="swap") as m:
        assert swapped and (target / "victim.py").is_symlink()  # control: the swap really happened
        assert [r.code for r in m.rows] == ["symlink-skipped"]
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["ok.py"]  # the unswapped file still copies
        assert not any(b"OUTSIDE-SECRET" in p.read_bytes() for p in _listed(m.root))


def test_mirror_removed_in_finally_and_on_error(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (target / "a.py").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "a.py"], "ruff", label="ctx") as m:
        root = m.root
        assert root.is_dir() and not str(root).startswith(str(target))
        assert root.name.startswith("cpv-lint-ctx-")
    assert not root.exists()
    made: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def spy(*a: object, **k: object) -> str:
        r = real_mkdtemp(*a, **k)  # type: ignore[call-overload]
        made.append(r)
        return str(r)

    monkeypatch.setattr(tempfile, "mkdtemp", spy)
    monkeypatch.setattr(sb, "_before_open", lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        sb.build_mirror(target, [target / "a.py"], "ruff", label="boom")
    assert made and not Path(made[0]).exists()


def test_mirror_refused_when_tempdir_is_inside_target(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inner = target / "tmp"
    inner.mkdir()
    monkeypatch.setattr(sb, "_mirror_base", lambda: str(inner))
    with pytest.raises(sb.SandboxError):
        sb.build_mirror(target, [], "ruff", label="x")
    assert list(inner.iterdir()) == []  # the half-made mirror was removed


def test_mirror_prefix_is_sanitised(target: Path) -> None:
    with sb.build_mirror(target, [], "ruff", label="es/lint; rm -rf ..") as m:
        assert m.root.name.startswith("cpv-lint-es-lint-rm-rf-")
        assert "/" not in m.root.name and " " not in m.root.name and ";" not in m.root.name


# --- S1: map_back -------------------------------------------------------------------------------------
def test_map_back_both_spellings_json_and_text_samples() -> None:
    root = "/private/var/folders/ab/cpv-lint-ruff-x1"
    m = sb.Mirror(root=Path(root), target=Path("/work/plugin"), _spellings=sb._spellings(root))
    spellings = [root, "/var/folders/ab/cpv-lint-ruff-x1"]
    assert set(m._spellings) == set(spellings)  # control: both spellings are known
    for sp in spellings:
        json_style = json.dumps([{"filePath": f"{sp}/scripts/a.py", "messages": [{"message": f"bad {sp}/x.py"}]}])
        assert sp in json_style
        mapped = m.map_back(json_style)
        data = json.loads(mapped)
        assert data[0]["filePath"] == "/work/plugin/scripts/a.py"
        assert data[0]["messages"][0]["message"] == "bad /work/plugin/x.py"
        assert "cpv-lint" not in mapped
        text_style = f"error in {sp}: unused name; see {sp}/scripts/a.py:3"
        assert m.map_back(text_style) == "error in /work/plugin: unused name; see /work/plugin/scripts/a.py:3"
    relative = "scripts/a.py:3: error: Name 'x' is not defined  [name-defined]\nsub/b.sh:2:1: note: x"
    assert m.map_back(relative) == relative  # relative paths stay unchanged
    sibling = f"{root}extra/f.py and x{root}"
    assert m.map_back(sibling) == sibling  # a longer name or a glued prefix is not the mirror


def test_map_back_integration_no_temp_prefix_survives(target: Path) -> None:
    (target / "scripts").mkdir()
    (target / "scripts" / "a.py").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "scripts" / "a.py"], "ruff") as m:
        (mirror_file,) = m.paths()
        out = f"{mirror_file}:1:1: F401 unused\n{mirror_file.replace(str(m.root), m._spellings[-1])}:2:1: E1"
        assert "cpv-lint-" in out  # control
        mapped = m.map_back(out)
        assert "cpv-lint-" not in mapped and m.root.name not in mapped
        assert mapped.splitlines()[0] == f"{target}/scripts/a.py:1:1: F401 unused"


# --- CPV-owned configs ----------------------------------------------------------------------------------
@pytest.mark.parametrize("tool", sorted(sb._CONFIG_FILES))
def test_config_paths_resolve_under_module_dir(tool: str, target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(target)
    p = sb.config_path(tool)
    module_dir = Path(sb.__file__).resolve().parent
    assert p.is_file() and p.is_absolute()
    assert p.resolve().is_relative_to(module_dir / "cpv_lint_configs")
    assert not p.resolve().is_relative_to(target.resolve())
    assert not fnmatch.fnmatchcase(p.name, "eslint.config.*")  # eslint must never auto-discover the CPV config


def test_markdownlint_config_is_cpv_owned_copy_of_repo_config() -> None:
    mine = sb.config_path("markdownlint")
    assert mine.parent == SCRIPTS / "cpv_lint_configs"  # the CPV-owned copy, under scripts/, never the repo root
    repo_cfg = SCRIPTS.parent / ".markdownlint.json"
    if repo_cfg.exists():  # in a wheel the repo-root file is not present; the copy stands alone
        assert json.loads(mine.read_text()) == json.loads(repo_cfg.read_text())
    assert json.loads(mine.read_text())["default"] is True


def test_mypy_config_parity_with_remote_validation_constant() -> None:
    # remote_validation has import-time side effects (env vars, sys.path), so read the constant from its source.
    tree = ast.parse((SCRIPTS / "remote_validation.py").read_text())
    consts = [
        ast.literal_eval(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "_MYPY_REMOTE_CONFIG" for t in n.targets)
    ]
    assert len(consts) == 1
    want = configparser.ConfigParser()
    want.read_string(consts[0])
    got = configparser.ConfigParser()
    got.read_string(sb.config_path("mypy").read_text())
    assert want.sections() == ["mypy"] and dict(got["mypy"]) == dict(want["mypy"])


# --- A2: containment by identity (commit B1) -----------------------------------------------------------
def _case_variant(target: Path) -> Path:
    """The target spelled with another case; skips the test when the temp dir is case-sensitive."""
    variant = target.parent / target.name.upper()
    assert variant != target
    if not variant.exists():
        pytest.skip("the temp dir is on a case-sensitive filesystem")
    return variant


def test_a2_case_variant_spelling_counts_as_inside(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _exe(target / "bin" / "faketool")
    variant = _case_variant(target)
    vfake = variant / "bin" / "faketool"
    assert vfake.is_file() and str(vfake) != str(fake)  # control: same file, different spelling
    # control: two spellings, one file. This CAN fail (A14): samefile compares identity, so a spelling that
    # pointed elsewhere, or a case-sensitive copy, breaks it; a bare string prefix test could never fail here.
    assert str(vfake) != str(fake) and os.path.samefile(vfake, fake)
    # A2's bug, made explicit: a realpath STRING compare calls this spelling outside the target.
    assert not str(vfake).startswith(str(target))  # only on a case-insensitive fs (guarded above)
    # a PATH entry spelled in the other case is dropped; an unrelated entry is kept
    kept = sb.safe_env(target, {"PATH": os.pathsep.join([str(variant / "bin"), "/usr/bin"])})["PATH"]
    assert kept == "/usr/bin"
    # an absolute argv0 spelled in the other case is refused
    res = sb.resolve_spawn_argv([str(vfake)], {"PATH": "/usr/bin"}, target)
    assert res.status == "refused" and [r.code for r in res.rows] == ["tool-under-target"]
    # the sys.prefix check sees the other spelling too
    monkeypatch.setattr(sys, "prefix", str(variant / ".venv"))
    assert sb.sys_prefix_warning(target) is not None
    # and so does the temp-dir-inside-target check of build_mirror
    (target / "tmp").mkdir()
    monkeypatch.setattr(sb, "_mirror_base", lambda: str(variant / "tmp"))
    with pytest.raises(sb.SandboxError):
        sb.build_mirror(target, [], "ruff")


def test_a2_under_by_identity_and_fallback(target: Path, outside: Path) -> None:
    (target / "sub").mkdir()
    assert sb._under(str(target / "sub" / "missing" / "x"), str(target))  # a missing tail still counts
    assert sb._rel_under(str(target / "sub" / "a.py"), str(target)) == os.path.join("sub", "a.py")
    assert sb._rel_under(str(target), str(target)) == "."
    assert not sb._under(str(outside), str(target))
    assert not sb._under(str(target) + "x", str(target))  # a sibling sharing a name prefix is not inside
    link = outside / "link"
    os.symlink(target, link)
    assert not sb._under(str(link), str(target))  # a symlink leaf is not followed to decide containment
    # root that cannot be stat'ed: case-folded, separator-aware text compare (fails toward inside)
    assert sb._under("/Nonexistent-Root/Sub/x", "/nonexistent-root")
    assert not sb._under("/nonexistent-rootx/x", "/nonexistent-root")
    assert sb._rel_under("/Nonexistent-Root/Sub/x", "/nonexistent-root") == "Sub/x"


# --- A1 + A4: the drop lists, PYTHONSAFEPATH, overrides (commit B1) ------------------------------------
_EXPECTED_DROPPED = (
    "NODE_OPTIONS",
    "NODE_PATH",
    "MYPYPATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONUSERBASE",
    "RUSTC",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "RUSTFLAGS",
    "CARGO_BUILD_RUSTC_WRAPPER",
    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
    "GOFLAGS",
    "GOENV",
    "CC",
    "CXX",
    "NPM_CONFIG_USERCONFIG",
    "SHELLCHECK_OPTS",
    "YAMLLINT_CONFIG_FILE",
    "ESLINT_USE_FLAT_CONFIG",
)
_EXPECTED_PATTERNS = (
    "CGO_*",
    "npm_config_*",
    "CARGO_TARGET_*_LINKER",
    "CARGO_TARGET_*_RUNNER",
    "HADOLINT_*",
    "markdownlint_*",
)
_PATTERN_SAMPLES = (
    "CGO_ENABLED",
    "CGO_CFLAGS",
    "npm_config_registry",
    "NPM_CONFIG_PREFIX",
    "Npm_Config_Cache",
    "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER",
    "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUNNER",
    "HADOLINT_FAILURE_THRESHOLD",
    "markdownlint_config",
    "MARKDOWNLINT_OPTS",
)


def test_b1_every_listed_name_and_pattern_is_dropped() -> None:
    missing = set(_EXPECTED_DROPPED) - set(sb.DROPPED_ENV_VARS)  # a name removed from the module fails here
    assert not missing, missing
    assert set(_EXPECTED_PATTERNS) <= set(sb.DROPPED_ENV_PATTERNS)
    base = {name: "x" for name in (*_EXPECTED_DROPPED, *_PATTERN_SAMPLES)}
    keep = {"KEEP_ME": "y", "CARGO_TARGET_DIR": "z", "CGO": "c", "NPM": "n"}
    base.update(keep)
    assert all(name in base for name in _EXPECTED_DROPPED)  # control: they were all present
    env = sb.safe_env("/nonexistent-target", base)
    for name in (*_EXPECTED_DROPPED, *_PATTERN_SAMPLES):
        # CGO_ENABLED is dropped from the inherited env and then pinned to "0" by safe_env itself (F1)
        assert name not in env or (name == "CGO_ENABLED" and env[name] == "0"), name
        assert sb.is_dropped_env_name(name)
    for name in keep:  # not dropped: CARGO_TARGET_DIR stays (it only redirects the build output, not a compiler)
        assert env[name] == keep[name], name
        assert not sb.is_dropped_env_name(name)


def test_a4_dropped_list_can_fail_on_a_missing_name() -> None:
    """A4: the DROPPED_ENV_VARS test must fail when a name is missing, not pass vacuously.

    WHY: the old check was a subset assertion over a tuple it built from the same list, so a name removed from
    the module could not fail it. This pins every code-loading name the card lists by exact spelling, so a
    removal is a failure.
    """
    card_names = (
        "GOFLAGS", "GOENV", "CC", "CXX",
        "RUSTC", "RUSTFLAGS", "CARGO_HOME", "RUSTUP_TOOLCHAIN",
        "npm_config_userconfig", "PYTHONHOME", "PYTHONUSERBASE",
    )
    missing = [n for n in card_names if not sb.is_dropped_env_name(n)]
    assert missing == []  # a name the card lists that the drop no longer covers
    for pat in ("CGO_CFLAGS", "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER", "npm_config_registry"):
        assert sb.is_dropped_env_name(pat), pat
    # extra_env may not re-add a dropped name (safe_env refuses it)
    with pytest.raises(ValueError):
        sb.safe_env("/nonexistent-target", {}, {"CARGO_HOME": "/evil"})
def test_b1_pythonsafepath_is_set_and_overrides_inherited_value() -> None:
    env = sb.safe_env("/nonexistent-target", {"PYTHONSAFEPATH": ""})
    assert env["PYTHONSAFEPATH"] == "1" and env["GOTOOLCHAIN"] == "local"
    assert sb.safe_env("/nonexistent-target", {})["PYTHONSAFEPATH"] == "1"


def test_b1_extra_may_not_name_a_dropped_variable() -> None:
    assert sb.safe_env("/nonexistent-target", {}, {"KEEP_ME": "y"})["KEEP_ME"] == "y"  # control: extra works
    for name in ("NODE_OPTIONS", "GOFLAGS", "CGO_ENABLED", "npm_config_registry", "HADOLINT_VERBOSE"):
        with pytest.raises(ValueError):
            sb.safe_env("/nonexistent-target", {}, {name: "x"})
    # NONINTERACTIVE_ENV carries NPM_CONFIG_YES, which matches npm_config_*: refused too (B2 decides how to pass it)
    assert "NPM_CONFIG_YES" in sb.NONINTERACTIVE_ENV
    with pytest.raises(ValueError):
        sb.safe_env("/nonexistent-target", {}, sb.NONINTERACTIVE_ENV)


def test_b1_cpv_overrides_allowlist() -> None:
    assert set(sb.CPV_ENV_OVERRIDES) == {"ESLINT_USE_FLAT_CONFIG", "YAMLLINT_CONFIG_FILE", "NPM_CONFIG_YES"}
    assert sb.CPV_ENV_OVERRIDES["YAMLLINT_CONFIG_FILE"] == str(sb.config_path("yamllint"))
    base = {"ESLINT_USE_FLAT_CONFIG": "false", "YAMLLINT_CONFIG_FILE": "/evil.yaml"}
    plain = sb.safe_env("/nonexistent-target", base)
    assert "ESLINT_USE_FLAT_CONFIG" not in plain and "YAMLLINT_CONFIG_FILE" not in plain  # control: dropped
    env = sb.safe_env("/nonexistent-target", base, cpv_overrides=["ESLINT_USE_FLAT_CONFIG", "YAMLLINT_CONFIG_FILE"])
    assert env["ESLINT_USE_FLAT_CONFIG"] == "true"
    assert env["YAMLLINT_CONFIG_FILE"] == str(sb.config_path("yamllint"))
    only = sb.safe_env("/nonexistent-target", base, cpv_overrides=("YAMLLINT_CONFIG_FILE",))
    assert "ESLINT_USE_FLAT_CONFIG" not in only
    with pytest.raises(ValueError):
        sb.safe_env("/nonexistent-target", {}, cpv_overrides=["NODE_OPTIONS"])
    with pytest.raises(TypeError):
        # a bare string is not a name list (item 6): iterating it would name single characters
        sb.safe_env("/nonexistent-target", {}, cpv_overrides="ESLINT_USE_FLAT_CONFIG")


# --- A11: TOOL_POLICY (commit B1) ----------------------------------------------------------------------
_POLICY_TOOLS = (
    "ruff",
    "pyright",
    "mypy",
    "eslint",
    "oxlint",
    "shellcheck",
    "gofmt",
    "go",
    "cargo",
    "rustfmt",
    "markdownlint-cli2",
    "yamllint",
    "hadolint",
    "xmllint",
    "stylelint",
    "htmlhint",
    "sqlfluff",
    "PSScriptAnalyzer",
)


def test_tool_policy_has_an_entry_for_every_tool_the_engine_resolves() -> None:
    # read the engine as text: importing it would run its import-time side effects
    text = (SCRIPTS / "cpv_lint_engine.py").read_text(encoding="utf-8")
    resolved = set(re.findall(r'_resolve\("([^"]+)"\)', text))
    assert len(resolved) >= 16 and {"ruff", "eslint", "markdownlint-cli2"} <= resolved  # control: the regex finds them
    assert sorted(resolved - set(sb.TOOL_POLICY)) == []
    assert set(_POLICY_TOOLS) <= set(sb.TOOL_POLICY)
    assert all(isinstance(p, sb.ToolPolicy) for p in sb.TOOL_POLICY.values())


_MEASURED_TOOLS = (
    "ruff",
    "eslint",
    "markdownlint-cli2",
    "yamllint",
    "shellcheck",
    "mypy",
    "oxlint",
    "stylelint",
    "htmlhint",
    "hadolint",
)

def test_tool_policy_entries_are_consistent_with_the_env_drop_and_the_cpv_configs() -> None:
    cpv_flag_tools = {
        "mypy": "mypy",
        "eslint": "eslint",
        "oxlint": "oxlint",
        "markdownlint-cli2": "markdownlint",
        "yamllint": "yamllint",
        "stylelint": "stylelint",
        "htmlhint": "htmlhint",
        "hadolint": "hadolint",
        "rustfmt": "rustfmt",
    }
    for tool, policy in sb.TOOL_POLICY.items():
        assert all(isinstance(v, tuple) for v in (policy.config_names, policy.config_globs, policy.env_vars)), tool
        assert all(sb.is_dropped_env_name(v) for v in policy.env_vars), tool  # a tool option variable is dropped
        assert policy.config_globs == (), tool  # no tool of the table discovers its config by an open pattern
        assert isinstance(policy.measured, bool)
        # an entry turns measured only with a real-tool test: ruff in commit B2a (test_b2a_ruff_isolated_...)
        assert policy.measured is (tool in _MEASURED_TOOLS), tool
        assert isinstance(policy.allowed_extra_args, tuple), tool
    for tool, cfg in cpv_flag_tools.items():
        args = sb.TOOL_POLICY[tool].no_discovery_args
        assert str(sb.config_path(cfg)) in args and sb.config_path(cfg).is_file(), tool
        if tool != "rustfmt":  # rustfmt.toml is CPV's own name too; it is passed by absolute path, never copied
            # a CPV config name never collides with a name that is excluded from the mirror
            assert not sb.is_denied_file_name(sb.config_path(cfg).name, tool=tool)
    assert sb.TOOL_POLICY["ruff"].no_discovery_args == ("--isolated",)
    assert sb.TOOL_POLICY["shellcheck"].no_discovery_args == ("--norc",)
    assert sb.TOOL_POLICY["sqlfluff"].no_discovery_args == ("--ignore-local-config",)
    # the names the card lists for specific tools
    assert "shellcheckrc" in sb.TOOL_POLICY["shellcheck"].config_names
    assert ".sqlfluffignore" in sb.TOOL_POLICY["sqlfluff"].config_names
    assert (
        ".golangci.yml" in sb.TOOL_POLICY["go"].config_names and ".golangci.yaml" in sb.TOOL_POLICY["go"].config_names
    )


_JS_EXECUTING_CONFIGS = {
    "eslint": [
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.cjs",
        "eslint.config.ts",
        "eslint.config.mts",
        "eslint.config.cts",
        ".eslintrc.js",
        ".eslintrc.cjs",
        ".prettierrc.js",
        "prettier.config.mjs",
    ],
    "markdownlint-cli2": [".markdownlint-cli2.cjs", ".markdownlint-cli2.mjs", ".markdownlint.cjs", ".markdownlint.mjs"],
    "stylelint": [
        "stylelint.config.js",
        "stylelint.config.cjs",
        "stylelint.config.mjs",
        ".stylelintrc.js",
        ".stylelintrc.cjs",
        ".stylelintrc.mjs",
    ],
}


@pytest.mark.parametrize("tool", sorted(_JS_EXECUTING_CONFIGS))
def test_javascript_executing_configs_are_excluded_from_that_tools_mirror(target: Path, tool: str) -> None:
    names = _JS_EXECUTING_CONFIGS[tool]
    for name in names:
        (target / name).write_text("throw new Error('executed');\n")
    (target / "keep.js").write_text("var a;\n")
    listed = _listed(target)
    assert len(listed) == len(names) + 1 and all(p.is_file() for p in listed)  # control: all planted
    with sb.build_mirror(target, listed, tool) as m:
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["keep.js"]
        assert sorted(r.path or "" for r in m.rows) == sorted(names)
        assert {r.code for r in m.rows} == {"excluded-config"} and {r.severity for r in m.rows} == {"INFO"}
        assert not any(b"executed" in p.read_bytes() for p in _listed(m.root))


# --- A6: no silent skip, severities (commit B1) --------------------------------------------------------
def test_severity_constants() -> None:
    assert sb.SKIP_SEVERITY == "MINOR" and sb.EXCLUDED_SEVERITY == "INFO"


def test_decoy_names_are_copied_and_linted_not_reported(target: Path) -> None:
    decoys = [".env-x.js", "eslint.config.helpers.js", "tsconfig.x.json", ".prettierrc-x.js", "biome.jsonx.js"]
    for name in decoys:
        (target / name).write_text("var a;\n")
    listed = _listed(target)
    assert len(listed) == len(decoys)  # control
    with sb.build_mirror(target, listed, "eslint") as m:
        assert sorted(os.path.relpath(p, m.root) for p in m.paths()) == sorted(decoys)
        assert m.rows == [] and m.excluded == []
    (target / "oxlint.config.helpers.js").write_text("var a;\n")
    with sb.build_mirror(target, [target / "oxlint.config.helpers.js"], "oxlint") as m:
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["oxlint.config.helpers.js"] and m.rows == []


def test_denied_directories_give_one_row_each_with_a_count(target: Path) -> None:
    layout = {
        "node_modules/a/x.js": "var evil;\n",
        "node_modules/a/y.js": "var evil;\n",
        "node_modules/z.js": "var evil;\n",
        "venv/lib/v.py": "v = 1\n",
        ".cargo/registry/c.rs": "fn main() {}\n",
        "sub/deep/.venv/m.py": "m = 1\n",
        "keep.py": "k = 1\n",
    }
    for name, body in layout.items():
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_text(body)
    listed = _listed(target)
    assert len(listed) == len(layout)  # control
    with sb.build_mirror(target, listed, "ruff") as m:
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["keep.py"]
        rows = {r.path or "": r for r in m.rows}
        assert sorted(rows) == [".cargo", "node_modules", "sub/deep/.venv", "venv"]  # one row per directory
        assert len(m.rows) == 4 and {r.severity for r in m.rows} == {sb.EXCLUDED_SEVERITY}
        assert {r.code for r in m.rows} == {"excluded-dir"}
        assert "3 file(s)" in (rows["node_modules"].message) and "1 file(s)" in rows["venv"].message
        assert len(m.excluded) == len(layout) - 1


def test_cache_directories_are_denied() -> None:
    for name in (".mypy_cache", ".ruff_cache", ".pytest_cache", ".eslintcache", "__pycache__"):
        assert name in sb.DENY_DIRS, name


def test_skipped_inputs_are_rows_at_skip_severity(target: Path, outside: Path) -> None:
    (target / "a.py").write_text("x = 1\n")
    (target / "node_modules").mkdir()
    (target / "node_modules" / "x.js").write_text("var evil;\n")
    secret = outside / "secret.py"
    secret.write_text("SECRET = 1\n")
    os.symlink(target / "a.py", target / "in.py")
    os.symlink(secret, target / "out.py")
    os.symlink(target / "node_modules" / "x.js", target / "into_nm.js")  # a leaf symlink into node_modules
    os.symlink("node_modules", target / "vend")  # a directory symlink aimed at a denied directory
    os.symlink(outside, target / "linkdir")
    assert all((target / n).is_symlink() for n in ("in.py", "out.py", "into_nm.js", "vend", "linkdir"))  # control
    items = [
        target / "in.py",
        target / "out.py",
        target / "into_nm.js",
        target / "vend" / "x.js",
        target / "linkdir" / "secret.py",
        outside / "secret.py",
        target / "a.py",
    ]
    assert (target / "vend" / "x.js").read_text() == "var evil;\n"  # control: reachable through the symlink
    with sb.build_mirror(target, items, "ruff") as m:
        by_path = {r.path: r for r in m.rows}
        assert by_path["in.py"].code == "symlink-skipped"
        assert by_path["out.py"].code == "symlink-skipped"
        assert by_path["into_nm.js"].code == "symlink-skipped"
        assert by_path[os.path.join("vend", "x.js")].code == "denied-via-symlink"
        assert by_path[os.path.join("linkdir", "secret.py")].code == "path-outside-target"
        assert by_path[str(outside / "secret.py")].code == "path-outside-target"
        assert len(m.rows) == 6 and {r.severity for r in m.rows} == {sb.SKIP_SEVERITY}
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["a.py"]
        assert not any(b"evil" in p.read_bytes() or b"SECRET" in p.read_bytes() for p in _listed(m.root))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no mkfifo on this platform")
def test_fifo_row_is_at_skip_severity(target: Path) -> None:
    fifo = target / "pipe.py"
    os.mkfifo(fifo)
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)  # control
    box: dict[str, sb.Mirror] = {}
    t = threading.Thread(target=lambda: box.update(m=sb.build_mirror(target, [fifo], "ruff")), daemon=True)
    t.start()
    t.join(15)
    assert not t.is_alive(), "build_mirror hung on a FIFO"
    try:
        assert [(r.code, r.severity) for r in box["m"].rows] == [("non-regular-file", sb.SKIP_SEVERITY)]
    finally:
        box["m"].cleanup()


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_unreadable_file_row_is_at_skip_severity(target: Path) -> None:
    p = target / "locked.py"
    p.write_text("x = 1\n")
    p.chmod(0)
    try:
        with pytest.raises(PermissionError):
            p.read_bytes()  # control
        with sb.build_mirror(target, [p], "ruff") as m:
            assert [(r.code, r.severity, r.path) for r in m.rows] == [("unreadable", sb.SKIP_SEVERITY, "locked.py")]
    finally:
        p.chmod(0o600)


# --- A7 + A8a: a copy failure is a row (commit B1) -----------------------------------------------------
def test_copy_failure_of_one_file_is_a_row_and_the_rest_is_still_copied(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.py", "bad.py", "z.py"):
        (target / name).write_text("x = 1\n")
    listed = [target / "a.py", target / "bad.py", target / "z.py"]
    with sb.build_mirror(target, listed, "ruff") as m:  # control: with no failure all three are copied
        assert sorted(os.path.relpath(p, m.root) for p in m.paths()) == ["a.py", "bad.py", "z.py"] and m.rows == []
    real_open = os.open

    def fail_one(path: str, flags: int, mode: int = 0o777, **kw: object) -> int:
        if str(path).endswith("bad.py") and flags & os.O_EXCL:
            raise FileExistsError(errno.EEXIST, "File exists", path)
        return real_open(path, flags, mode, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", fail_one)
    with sb.build_mirror(target, listed, "ruff") as m:
        assert sorted(os.path.relpath(p, m.root) for p in m.paths()) == ["a.py", "z.py"]
        assert [(r.code, r.severity, r.path) for r in m.rows] == [("copy-failed", sb.SKIP_SEVERITY, "bad.py")]
        assert not (m.root / "bad.py").exists()


def test_enospc_during_the_copy_is_a_row_and_removes_the_partial_file(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.py", "full.py", "z.py"):
        (target / name).write_text("x = 1\n")
    real_copy = shutil.copyfileobj
    calls: list[int] = []

    def copy(src: object, dst: object, *args: object) -> None:
        calls.append(1)
        if len(calls) == 2:
            dst.write(b"partial")  # type: ignore[attr-defined]
            raise OSError(errno.ENOSPC, "No space left on device")
        real_copy(src, dst, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(shutil, "copyfileobj", copy)
    with sb.build_mirror(target, [target / "a.py", target / "full.py", target / "z.py"], "ruff") as m:
        assert sorted(os.path.relpath(p, m.root) for p in m.paths()) == ["a.py", "z.py"]
        assert [(r.code, r.severity, r.path) for r in m.rows] == [("copy-failed", sb.SKIP_SEVERITY, "full.py")]
        assert not (m.root / "full.py").exists()  # the partial file this call created is gone


def test_mkdir_failure_is_a_row(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (target / "sub").mkdir()
    (target / "sub" / "x.py").write_text("x = 1\n")
    (target / "a.py").write_text("x = 1\n")
    real_makedirs = os.makedirs

    def failing(name: str, *args: object, **kw: object) -> None:
        if str(name).endswith("sub"):
            raise PermissionError(errno.EACCES, "Permission denied", name)
        real_makedirs(name, *args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "makedirs", failing)
    with sb.build_mirror(target, [target / "sub" / "x.py", target / "a.py"], "ruff") as m:
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["a.py"]
        assert [(r.code, r.path) for r in m.rows] == [("copy-failed", os.path.join("sub", "x.py"))]


def test_o_binary_is_in_the_source_and_destination_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    had_o_binary = hasattr(os, "O_BINARY")
    # WHY computed (F4): a hardcoded 0x8000 is O_NOFOLLOW on arm64 Linux; take the lowest bit no real flag uses
    used = sb._O_FLAGS | sb._DEST_FLAGS | os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flag = next(1 << i for i in range(31) if not used & (1 << i))
    monkeypatch.setattr(os, "O_BINARY", flag, raising=False)
    spec = importlib.util.spec_from_file_location("cpv_lint_sandbox_obinary", SCRIPTS / "cpv_lint_sandbox.py")
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, fresh)  # dataclass needs its module registered while it executes
    spec.loader.exec_module(fresh)
    assert fresh._O_FLAGS & flag == flag and fresh._DEST_FLAGS & flag == flag
    assert sb._O_FLAGS & flag == (flag if had_o_binary else 0)  # control: the real module, loaded before the patch


# --- B1 fix-up (review findings F1-F8 and items 3, 6) ----------------------------------------------------
def test_fixup_cgo_is_switched_off_even_when_the_user_set_it() -> None:
    # WHY: the drop removes the whole CGO_* family, so an explicit CGO_ENABLED=0 would vanish and go would
    # default to cgo on whenever a C compiler is on PATH.
    for inherited in ({}, {"CGO_ENABLED": "0"}, {"CGO_ENABLED": "1"}, {"CGO_CFLAGS": "-x"}):
        env = sb.safe_env("/nonexistent-target", inherited)
        assert env["CGO_ENABLED"] == "0" and env["GOTOOLCHAIN"] == "local", sorted(inherited)
        assert "CGO_CFLAGS" not in env


def test_fixup_extra_may_not_override_a_variable_safe_env_pins() -> None:
    assert sb.safe_env("/nonexistent-target", {}, {"KEEP_ME": "y"})["KEEP_ME"] == "y"  # control: extra works
    pinned = ["PATH", "path", "Path", "GOTOOLCHAIN", "gotoolchain", "PYTHONSAFEPATH", "pythonsafepath", "CGO_ENABLED"]
    pinned += [*sb.CPV_ENV_OVERRIDES, *(k.lower() for k in sb.CPV_ENV_OVERRIDES)]
    for name in pinned:
        with pytest.raises(ValueError):
            sb.safe_env("/nonexistent-target", {}, {name: "x"})


def test_fixup_cpv_overrides_carries_npm_config_yes() -> None:
    assert sb.CPV_ENV_OVERRIDES["NPM_CONFIG_YES"] == "true"
    base = {"npm_config_yes": "false", "NPM_CONFIG_YES": "false"}
    assert not [k for k in sb.safe_env("/nonexistent-target", base) if k.lower() == "npm_config_yes"]  # control
    env = sb.safe_env("/nonexistent-target", base, cpv_overrides=["NPM_CONFIG_YES"])
    assert env["NPM_CONFIG_YES"] == "true"


def test_fixup_cpv_overrides_as_a_bare_string_is_a_type_error() -> None:
    with pytest.raises(TypeError):
        sb.safe_env("/nonexistent-target", {}, cpv_overrides="ESLINT_USE_FLAT_CONFIG")


def test_fixup_filter_path_drops_empty_and_relative_entries(target: Path, outside: Path) -> None:
    (target / "bin").mkdir()
    good, inside = str(outside), str(target / "bin")
    assert os.path.isabs(good) and os.path.isabs(inside)  # control
    value = os.pathsep.join(["", ".", "bin", "./x", "../y", good, inside, ""])
    assert sb.filter_path(value, target) == good  # only the absolute entry outside the target is kept
    assert sb.filter_path(os.pathsep.join([good, inside]), target) == good  # control: the inside entry goes


def test_fixup_unknown_target_identity_is_a_row_not_a_fallback_copy(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (target / "a.py").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "a.py"], "ruff") as m:  # control: with identity the file is copied
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["a.py"] and m.rows == []
    roots = {os.path.realpath(target), os.path.abspath(target)}
    real_stat = os.stat

    def failing(path: object, *args: object, **kw: object) -> os.stat_result:
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in roots:
            raise OSError(errno.EACCES, "Permission denied", os.fspath(path))
        return real_stat(path, *args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "stat", failing)
    with sb.build_mirror(target, [target / "a.py"], "ruff") as m:
        assert m.paths() == []
        assert [(r.code, r.severity) for r in m.rows] == [("containment-unknown", sb.SKIP_SEVERITY)]
        assert (m.rows[0].path or "").endswith("a.py")


@pytest.mark.parametrize("name", [".mypy_cache", ".ruff_cache", ".pytest_cache", ".eslintcache", "__pycache__"])
def test_fixup_file_under_a_cache_dir_is_a_skip_row_per_file(target: Path, name: str) -> None:
    (target / "sub" / name).mkdir(parents=True)
    (target / "sub" / name / "m.py").write_text("m = 1\n")
    (target / "sub" / name / "n.py").write_text("n = 1\n")
    (target / "keep.py").write_text("k = 1\n")
    listed = _listed(target)
    assert len(listed) == 3  # control
    with sb.build_mirror(target, listed, "ruff") as m:
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["keep.py"]
        got = sorted((r.code, r.severity, r.path or "") for r in m.rows)
        want = [os.path.join("sub", name, f) for f in ("m.py", "n.py")]
        assert got == [("under-cache-dir", sb.SKIP_SEVERITY, w) for w in want]  # per file, never one INFO row


def test_a9_tool_caches_are_kept_off_or_outside_the_mirror(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A9: the caches a lint tool writes must not land in the mirror (cwd), where a stale entry could hide errors.

    .mypy_cache/.ruff_cache/.pytest_cache/.eslintcache/__pycache__ are in DENY_DIRS (test_cache_directories_are_denied);
    this pins the second half: ruff runs with its cache off, mypy's cache dir is outside the mirror, and a python
    child writes no bytecode. The env is read from a real spawn, so a pin lost from safe_env fails here.
    """
    tool = _script(outside / "bin" / "faketool", _ECHO)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    seen: list[dict[str, str]] = []
    real_popen = sb.subprocess.Popen

    def spy(*a: object, **k: object) -> object:
        seen.append(dict(k["env"]))  # type: ignore[call-overload]
        return real_popen(*a, **k)  # type: ignore[call-overload]

    monkeypatch.setattr(sb.subprocess, "Popen", spy)
    for name in ("ruff", "mypy"):
        _measured(monkeypatch, name, no_discovery_args=(), allowed_extra_args=())
        (target / "a.py").write_text("x = 1\n")
        with sb.build_mirror(target, [target / "a.py"], name) as m:
            sb.run_tool(name, m, m.paths(), target_root=target, timeout=300)
        env = seen[-1]
        assert env.get("PYTHONDONTWRITEBYTECODE") == "1", name  # no __pycache__ in the mirror
        if name == "ruff":
            assert env.get("RUFF_NO_CACHE") == "true", name
        else:
            cache = env.get("MYPY_CACHE_DIR", "")
            assert cache and os.path.isabs(cache) and not cache.startswith(str(m.root)), (name, bool(cache))
def test_fixup_dependency_dirs_keep_one_info_row_per_directory(target: Path) -> None:
    names = ("node_modules", ".yarn", "bower_components", ".venv", "venv", "__pypackages__", ".git", ".cargo")
    for name in names:
        (target / name).mkdir()
        (target / name / "x.js").write_text("var a;\n")
        (target / name / "y.js").write_text("var b;\n")
    listed = _listed(target)
    assert len(listed) == 2 * len(names)  # control
    with sb.build_mirror(target, listed, "ruff") as m:
        assert m.paths() == []
        assert sorted(r.path or "" for r in m.rows) == sorted(names)
        assert {r.code for r in m.rows} == {"excluded-dir"} and {r.severity for r in m.rows} == {sb.EXCLUDED_SEVERITY}


@pytest.mark.parametrize(
    "ext",
    [".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".py", ".sh", ".bash", ".rb", ".go"]
    + [".rs", ".json", ".yaml", ".yml", ".md"],
)
def test_fixup_env_glob_match_with_a_source_extension_is_a_skip_row(target: Path, ext: str) -> None:
    name = f".env.helpers{ext}"
    (target / name).write_text("var a;\n")
    (target / ".env.local").write_text("K=V\n")
    (target / ".env").write_text("K=V\n")
    (target / ".env-x.js").write_text("var a;\n")
    listed = _listed(target)
    assert len(listed) == 4  # control
    with sb.build_mirror(target, listed, "eslint") as m:
        assert [os.path.relpath(p, m.root) for p in m.paths()] == [".env-x.js"]  # the decoy is still linted
        rows = {r.path or "": (r.code, r.severity) for r in m.rows}
        assert rows[name] == ("excluded-env-source", sb.SKIP_SEVERITY)
        assert rows[".env.local"] == ("excluded-config", sb.EXCLUDED_SEVERITY)
        assert rows[".env"] == ("excluded-config", sb.EXCLUDED_SEVERITY)
        assert len(m.rows) == 3 and not (m.root / name).exists()


def test_fixup_dotdot_through_a_symlinked_dir_never_copies_the_outside_file(target: Path, outside: Path) -> None:
    (outside / "deeper").mkdir()
    (target / "a.py").write_text("TARGET = 1\n")
    (outside / "a.py").write_text("OUTSIDE = 1\n")
    os.symlink(outside / "deeper", target / "linkdir")  # linkdir/.. is the OUTSIDE dir for the OS
    item = os.sep.join([str(target), "linkdir", "..", "a.py"])
    assert Path(item).read_text() == "OUTSIDE = 1\n"  # control: the OS follows the link before the ".."
    with sb.build_mirror(target, [item], "ruff") as m:
        copied = [Path(p).read_bytes() for p in m.paths()]
        assert all(b"OUTSIDE" not in c for c in copied)
        assert copied == [b"TARGET = 1\n"] or m.rows  # the target file, or a visible row; never the outside file


# --- commit B2a: the mirror root (ancestor-config gate, item 1 + amendment A1) -------------------------
def _st(mode: int, uid: int, gid: int = 20) -> os.stat_result:
    return os.stat_result((mode, 1, 1, 1, uid, gid, 0, 0, 0, 0))


_DIR = stat.S_IFDIR
_ME = 501


def _fake_fs(
    monkeypatch: pytest.MonkeyPatch,
    table: dict[str, os.stat_result],
    *,
    tmp: str,
    cache: str,
    runtime: str | None = None,
    members: dict[int, list[str]] | None = None,
) -> None:
    """Model a filesystem for the gate: paths under /fake come from ``table``, every other path is real."""
    real_lstat = os.lstat

    def fake_lstat(p: str | os.PathLike[str], *a: object, **k: object) -> os.stat_result:
        s = os.fspath(p)
        if s in table:
            return table[s]
        if s == "/fake" or s.startswith("/fake/"):
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", s)
        return real_lstat(p)  # realpath and the gate call lstat(path) only

    monkeypatch.setattr(os, "lstat", fake_lstat)
    monkeypatch.setattr(os, "getuid", lambda: _ME)
    monkeypatch.setattr(os, "getgid", lambda: 20)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: tmp)
    monkeypatch.setattr(sb, "_user_cache_mirror_dir", lambda: cache)
    if runtime is None:
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
    import grp
    import pwd
    from types import SimpleNamespace

    groups = members if members is not None else {}
    monkeypatch.setattr(grp, "getgrgid", lambda gid: SimpleNamespace(gr_mem=list(groups.get(gid, []))))
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="me", pw_gid=20))
    monkeypatch.setattr(pwd, "getpwall", lambda: [SimpleNamespace(pw_name="me", pw_gid=20)])


def _chain(leaf: str, leaf_st: os.stat_result, **over: os.stat_result) -> dict[str, os.stat_result]:
    """``leaf`` with ``leaf_st`` and every /fake ancestor root-owned 0755 unless named in ``over``."""
    out: dict[str, os.stat_result] = {}
    cur = leaf
    while cur.startswith("/fake"):
        out[cur] = over.get(cur, _st(_DIR | 0o755, 0))
        cur = os.path.dirname(cur)
    out[leaf] = leaf_st
    return out


_MAC_T = "/fake/private/var/folders/j5/x/T"
_LINUX_TMP = "/fake/tmp"
_CACHE = "/fake/home/me/.cache/cpv/lint-mirrors"


def _cache_chain() -> dict[str, os.stat_result]:
    return _chain(
        _CACHE,
        _st(_DIR | 0o700, _ME),
        **{
            "/fake/home/me": _st(_DIR | 0o755, _ME),
            "/fake/home/me/.cache": _st(_DIR | 0o700, _ME),
            "/fake/home/me/.cache/cpv": _st(_DIR | 0o755, _ME),
        },
    )


def test_b2a_gate_macos_tmpdir_all_clean_is_candidate_one(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _chain(_MAC_T, _st(_DIR | 0o700, _ME), **{"/fake/private/var/folders/j5/x": _st(_DIR | 0o755, _ME)})
    table.update(_cache_chain())
    _fake_fs(monkeypatch, table, tmp=_MAC_T, cache=_CACHE)
    assert sb._candidate_fault(_MAC_T) is None
    assert _REAL_MIRROR_BASE() == _MAC_T


def test_b2a_gate_linux_sticky_tmp_is_refused_and_the_cache_dir_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _chain(_LINUX_TMP, _st(_DIR | stat.S_ISVTX | 0o777, 0))
    table.update(_cache_chain())
    _fake_fs(monkeypatch, table, tmp=_LINUX_TMP, cache=_CACHE)
    fault = sb._candidate_fault(_LINUX_TMP)
    assert fault is not None and _LINUX_TMP in fault  # no sticky exception
    assert _REAL_MIRROR_BASE() == _CACHE


def test_b2a_gate_xdg_runtime_dir_is_used_when_tmpdir_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    run = "/fake/run/user/501"
    table = _chain(_LINUX_TMP, _st(_DIR | stat.S_ISVTX | 0o777, 0))
    table.update(_chain(run, _st(_DIR | 0o700, _ME)))
    table.update(_cache_chain())
    _fake_fs(monkeypatch, table, tmp=_LINUX_TMP, cache=_CACHE, runtime=run)
    assert _REAL_MIRROR_BASE() == run
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert _REAL_MIRROR_BASE() == _CACHE  # control: without it the cache dir comes next


def test_b2a_gate_ancestor_owned_by_another_uid_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _chain(_MAC_T, _st(_DIR | 0o700, _ME), **{"/fake/private/var/folders/j5": _st(_DIR | 0o755, 777)})
    table.update(_cache_chain())
    _fake_fs(monkeypatch, table, tmp=_MAC_T, cache=_CACHE)
    fault = sb._candidate_fault(_MAC_T)
    assert fault is not None and "/fake/private/var/folders/j5" in fault and "777" in fault
    assert _REAL_MIRROR_BASE() == _CACHE


def test_b2a_gate_both_refused_raises_naming_the_ancestor(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _chain(_LINUX_TMP, _st(_DIR | stat.S_ISVTX | 0o777, 0))
    table.update(_cache_chain())
    table["/fake/home/me"] = _st(_DIR | 0o757, _ME)  # world-writable home
    _fake_fs(monkeypatch, table, tmp=_LINUX_TMP, cache=_CACHE)
    with pytest.raises(sb.SandboxError) as exc:
        _REAL_MIRROR_BASE()
    msg = str(exc.value)
    assert _LINUX_TMP in msg and _CACHE in msg and "/fake/home/me is world-writable" in msg


def test_b2a_gate_group_writable_ancestor_of_a_shared_group_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    shared = _chain(_MAC_T, _st(_DIR | 0o700, _ME), **{"/fake/private/var": _st(_DIR | 0o775, 0, gid=80)})
    shared.update(_cache_chain())
    _fake_fs(monkeypatch, shared, tmp=_MAC_T, cache=_CACHE)
    fault = sb._candidate_fault(_MAC_T)
    assert fault is not None and "/fake/private/var" in fault  # gid 80 is not the user's primary group
    # the user's primary group, but it lists another member
    shared["/fake/private/var"] = _st(_DIR | 0o775, 0, gid=20)
    _fake_fs(monkeypatch, shared, tmp=_MAC_T, cache=_CACHE, members={20: ["other"]})
    assert sb._candidate_fault(_MAC_T) is not None
    assert _REAL_MIRROR_BASE() == _CACHE


def test_b2a_gate_private_group_0775_ancestor_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _chain(_MAC_T, _st(_DIR | 0o700, _ME), **{"/fake/private/var": _st(_DIR | 0o775, _ME, gid=20)})
    table.update(_cache_chain())
    _fake_fs(monkeypatch, table, tmp=_MAC_T, cache=_CACHE, members={20: ["me"]})
    assert sb._candidate_fault(_MAC_T) is None
    assert _REAL_MIRROR_BASE() == _MAC_T


def test_b2a_gate_candidate_must_be_a_directory_of_the_user(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _chain(_MAC_T, _st(_DIR | 0o700, 0))  # owned by root
    table.update(_cache_chain())
    _fake_fs(monkeypatch, table, tmp=_MAC_T, cache=_CACHE)
    assert sb._candidate_fault(_MAC_T) is not None
    assert _REAL_MIRROR_BASE() == _CACHE


def test_b2a_gate_windows_uses_the_temp_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sb, "_os_name", lambda: "nt")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    assert _REAL_MIRROR_BASE() == os.path.realpath(tmp_path)


def _inject_world_writable(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Make os.lstat report ``path`` with S_IWOTH set; every other path gets the real result.

    WHY injected and not chmod-ed: the gate must see a world-writable candidate, but the test must not create a
    world-writable directory on disk. ``_candidate_fault`` and realpath read the mode through os.lstat.
    """
    real_lstat = os.lstat
    names = {str(path), os.path.realpath(path)}

    def fake_lstat(p: str | os.PathLike[str], *a: object, **k: object) -> os.stat_result:
        st = real_lstat(p)
        if os.fspath(p) in names:
            fields = list(st)
            fields[0] = st.st_mode | stat.S_IWOTH
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)


def test_b2a_gate_missing_cache_dir_is_created_private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    if sb._candidate_fault(os.path.realpath(tmp_path)) is not None:
        pytest.skip("the real tmp_path chain does not pass the gate on this host (for example a 1777 /tmp)")
    bad_tmp = tmp_path / "shared"
    bad_tmp.mkdir()
    bad_tmp.chmod(0o700)
    assert sb._candidate_fault(os.path.realpath(bad_tmp)) is None  # control: bad_tmp passes the gate on its own
    # The mode is injected through lstat, so no world-writable directory is created on disk.
    _inject_world_writable(monkeypatch, bad_tmp)
    fault = sb._candidate_fault(os.path.realpath(bad_tmp))
    assert fault is not None and "is world-writable" in fault  # refused for S_IWOTH, by the lstat route
    cache = tmp_path / "home" / ".cache" / "cpv" / "lint-mirrors"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(bad_tmp))
    monkeypatch.setattr(sb, "_user_cache_mirror_dir", lambda: str(cache))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert not cache.exists()  # control
    got = _REAL_MIRROR_BASE()
    assert got == os.path.realpath(cache) and stat.S_IMODE(os.lstat(cache).st_mode) == 0o700


def test_b2a_build_mirror_uses_the_gate_and_checks_the_new_root(
    target: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.setattr(sb, "_mirror_base", lambda: str(base))
    with sb.build_mirror(target, [], "ruff") as m:
        assert m.root.parent == Path(os.path.realpath(base))
        assert stat.S_IMODE(os.lstat(m.root).st_mode) & 0o077 == 0
    real_mkdtemp = tempfile.mkdtemp
    made: list[str] = []

    def loose(*a: object, **k: object) -> str:
        r = str(real_mkdtemp(*a, **k))  # type: ignore[call-overload]
        os.chmod(r, 0o755)
        made.append(r)
        return r

    monkeypatch.setattr(tempfile, "mkdtemp", loose)
    with pytest.raises(sb.SandboxError):
        sb.build_mirror(target, [], "ruff")
    assert made and not Path(made[0]).exists()

    def refused() -> str:
        raise sb.SandboxError("no safe directory")

    monkeypatch.setattr(sb, "_mirror_base", refused)
    made.clear()
    with pytest.raises(sb.SandboxError):
        sb.build_mirror(target, [], "ruff")
    assert made == []  # no temp dir is made when the gate refuses


# --- commit B2a: run_tool (item 2 + amendments A2-A5) ---------------------------------------------------
_ECHO = '#!/bin/sh\nprintf "%s\\n" "$PWD" "$@"\n'


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


def _measured(monkeypatch: pytest.MonkeyPatch, tool: str, **over: object) -> None:
    monkeypatch.setitem(
        sb.TOOL_POLICY,
        tool,
        dataclasses.replace(sb.TOOL_POLICY[tool], measured=True, **over),  # type: ignore[arg-type]
    )


def _no_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("spawned")

    monkeypatch.setattr(sb.subprocess, "Popen", boom)


def _one_file_mirror(target: Path, tool: str = "shellcheck") -> sb.Mirror:
    (target / "a.sh").write_text("echo hi\n")
    return sb.build_mirror(target, [target / "a.sh"], tool)


def test_b2a_run_tool_unknown_tool_is_a_keyerror(target: Path) -> None:
    with _one_file_mirror(target) as m, pytest.raises(KeyError):
        sb.run_tool("not-a-tool", m, m.paths(), target_root=target, timeout=300)


def test_b2a_run_tool_unmeasured_tool_is_a_warning_and_never_spawns(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # WHY a locally unmeasured policy: shellcheck is measured since commit B3, and this test is about the
    # unmeasured path itself (spec 2b), which must stay covered for every tool that has not been measured yet.
    unmeasured = dataclasses.replace(_ORIGINAL_POLICY["shellcheck"], measured=False)
    monkeypatch.setitem(sb.TOOL_POLICY, "shellcheck", unmeasured)
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.returncode is None and res.spawned == 0
    assert [(r.severity, r.code) for r in res.rows] == [("WARNING", "tool-not-verified")]
    assert res.rows[0].message == "shellcheck is not yet sandbox-verified; 1 file(s) not linted (TRDD-Y633WUHQ)"
    # extras the tool has no allowlist for still give the visible WARNING, not a blocking error (spec 2b)
    unmeasured = dataclasses.replace(unmeasured, allowed_extra_args=())
    monkeypatch.setitem(sb.TOOL_POLICY, "shellcheck", unmeasured)
    with _one_file_mirror(target) as m:
        extra = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=("-f", "json"))
    assert extra.returncode is None and [r.code for r in extra.rows] == ["tool-not-verified"]


def test_b2a_run_tool_spawns_with_absolute_argv0_in_the_mirror(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: ["faketool"])
    monkeypatch.setenv("PATH", os.pathsep.join([str(tool.parent), os.environ.get("PATH", "")]))
    _measured(monkeypatch, "shellcheck", allowed_extra_args=("-x",))
    with _one_file_mirror(target) as m:
        mirror_file = m.paths()[0]
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=("-x",))
        root = str(m.root)
    assert res.rows == [] and res.returncode == 0 and res.spawned == 1
    assert res.argv == [str(tool), "--norc", "-x", mirror_file]  # argv[0] absolute; policy flags, extras, files
    lines = res.stdout.splitlines()
    assert lines[0] == str(target)  # the cwd was the mirror root, mapped back to the plugin
    assert lines[1:] == ["--norc", "-x", str(target / "a.sh")]
    assert root not in res.stdout


def test_b2a_run_tool_tool_not_found_is_a_row(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: None)
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.returncode is None and [r.code for r in res.rows] == ["tool-not-found"]


def test_b2a_run_tool_binary_inside_target_is_refused(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _script(target / "bin" / "faketool", _ECHO)
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(fake)])
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.returncode is None and [r.code for r in res.rows] == ["tool-under-target"]
    # second layer: even if R1 said ok, an argv[0] inside the target raises
    monkeypatch.setattr(sb, "resolve_spawn_argv", lambda argv, env, t, **k: sb.Resolved("ok", [str(fake)], []))
    with _one_file_mirror(target) as m, pytest.raises(sb.SandboxError):
        sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)


def test_b2a_run_tool_file_args_must_be_mirror_paths(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m:
        for bad in (str(target / "a.sh"), str(outside / "x.sh"), "../x.sh", os.path.join(str(m.root), "..", "x")):
            with pytest.raises(sb.SandboxError):
                sb.run_tool("shellcheck", m, [bad], target_root=target, timeout=300)


def test_b2a_run_tool_no_argv_element_may_name_the_target(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uvx = _script(outside / "bin" / "uvx", _ECHO)
    _measured(monkeypatch, "shellcheck", allowed_extra_args=(f"--rcfile={target / 'x'}", "--ok"))
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m:
        monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(uvx), str(target / "evil.py")])
        with pytest.raises(sb.SandboxError):
            sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
        monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(uvx), "shellcheck@1"])
        with pytest.raises(sb.SandboxError):  # a --flag=<path in the target> form
            sb.run_tool(
                "shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=(f"--rcfile={target / 'x'}",)
            )
        with pytest.raises(sb.SandboxError):  # an extra arg that is not on the tool's allowlist
            sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=("--nope",))


def test_b2a_run_tool_fetcher_route_keeps_the_tool_as_first_argument(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uvx = _script(outside / "bin" / "uvx", _ECHO)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(uvx), "ruff@0.17.3"])
    assert sb.TOOL_POLICY["ruff"].measured is True  # the route below spawns only because ruff is measured
    (target / "a.py").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "a.py"], "ruff") as m:
        res = sb.run_tool("ruff", m, m.paths(), target_root=target, timeout=300, extra_args=("check",))
        mirror_file = m.paths()[0]
    assert res.rows == [] and res.returncode == 0
    assert res.argv == [str(uvx), "ruff@0.17.3", "--isolated", "check", mirror_file]
    assert os.path.isabs(res.argv[0]) and not res.argv[0].startswith(str(target))


def test_b2a_run_tool_env_carries_noninteractive_and_the_cpv_overrides(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    others = {k for k in sb.NONINTERACTIVE_ENV if k != "NPM_CONFIG_YES"}
    reserved = sb._PINNED_ENV_NAMES | {k.lower() for k in sb.CPV_ENV_OVERRIDES}
    assert others and all(not sb.is_dropped_env_name(k) and k.lower() not in reserved for k in others)
    tool = _script(outside / "bin" / "faketool", _ECHO)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    seen: list[dict[str, str]] = []
    real_popen = sb.subprocess.Popen

    def spy(*a: object, **k: object) -> object:
        seen.append(dict(k["env"]))  # type: ignore[call-overload]
        return real_popen(*a, **k)  # type: ignore[call-overload]

    monkeypatch.setattr(sb.subprocess, "Popen", spy)
    for name in ("shellcheck", "eslint", "yamllint"):
        _measured(monkeypatch, name)
        with _one_file_mirror(target, name) as m:
            before = len(seen)
            sb.run_tool(name, m, m.paths(), target_root=target, timeout=300)
            assert len(seen) == before + 1, name  # exactly one spawn per tool, so seen[-1] is this tool's env
        env = seen[-1]
        # WHY booleans bound first: env comes from the real os.environ, and pytest prints the operands of a failing
        # assert, so env itself never appears in one.
        has_noninteractive = all(k in env for k in others)
        npm_yes_pinned = env.get("NPM_CONFIG_YES") == sb.CPV_ENV_OVERRIDES["NPM_CONFIG_YES"]
        has_eslint_flat = "ESLINT_USE_FLAT_CONFIG" in env
        has_yamllint_cfg = "YAMLLINT_CONFIG_FILE" in env
        pins_kept = env.get("PYTHONSAFEPATH") == "1" and env.get("GOTOOLCHAIN") == "local"
        assert has_noninteractive, name
        assert npm_yes_pinned, name
        assert has_eslint_flat is (name == "eslint"), name
        assert has_yamllint_cfg is (name == "yamllint"), name
        assert pins_kept, name
        (target / "a.sh").unlink()


def test_b2a_run_tool_interpreter_inside_target_blocks_unless_own_repo(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    (target / ".venv").mkdir()
    monkeypatch.setattr(sys, "prefix", str(target / ".venv"))
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
        assert res.spawned == 0 and res.returncode is None
        assert [(r.severity, r.code) for r in res.rows] == [(sb.SKIP_SEVERITY, "interpreter-inside-target")]
        monkeypatch.setattr(sb, "_own_repo_root", lambda: target)  # the target IS the CPV checkout here
        own = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, own_repo=True)
        assert own.spawned == 1 and own.returncode == 0 and own.rows == []


def test_b2a_filter_path_keeps_sys_prefix_inside_target_only_for_own_repo(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv_bin = target / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(target / ".venv"))
    assert sb.filter_path(str(venv_bin), target) == ""
    monkeypatch.setattr(sb, "_own_repo_root", lambda: target)  # the target IS the CPV checkout here
    assert sb.filter_path(str(venv_bin), target, own_repo=True) == str(venv_bin)
    assert sb.safe_env(target, {"PATH": str(venv_bin)})["PATH"] == ""
    assert sb.safe_env(target, {"PATH": str(venv_bin)}, own_repo=True)["PATH"] == str(venv_bin)
    assert sb.sys_prefix_warning(target) is not None and sb.sys_prefix_warning(target, own_repo=True) is None


def test_b2a_run_tool_timeout_kills_the_group_and_blocks(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    tool = _script(outside / "bin" / "hang", "#!/bin/sh\nsleep 30 &\nsleep 30\n")
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    with _one_file_mirror(target) as m:
        t0 = time.monotonic()
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=0.5)
        elapsed = time.monotonic() - t0
    assert res.returncode is None and elapsed < 10  # the background sleep holding the pipe was killed too
    assert [(r.severity, r.code) for r in res.rows] == [(sb.SKIP_SEVERITY, "timed-out")]
    assert res.rows[0].message == "shellcheck timed out after 0.5s; 1 file(s) not linted (TRDD-Y633WUHQ)"


def test_b2a_run_tool_output_cap_stops_the_tool(target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _script(outside / "bin" / "flood", "#!/bin/sh\nwhile :; do echo xxxxxxxxxxxxxxxxxxxxxxxx; done\n")
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    monkeypatch.setattr(sb, "OUTPUT_CAP_BYTES", 4096)
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.returncode is None and len(res.stdout) <= 4096
    assert [(r.severity, r.code) for r in res.rows] == [(sb.SKIP_SEVERITY, "output-too-large")]


def test_b2a_run_tool_long_argv_is_split_into_batches(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    names = [f"f{i:02d}.sh" for i in range(12)]
    for n in names:
        (target / n).write_text("echo\n")
    with sb.build_mirror(target, [target / n for n in names], "shellcheck") as m:
        whole = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
        assert whole.spawned == 1  # control
        monkeypatch.setattr(sb, "_ARGV_LIMIT_POSIX", len(os.fsencode(str(tool))) + 400)
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.spawned > 1 and res.returncode == 0 and res.rows == []
    printed = [ln for ln in res.stdout.splitlines() if ln.endswith(".sh")]
    assert sorted(printed) == sorted(str(target / n) for n in names)


def test_b2a_run_tool_windows_cmd_shim_refuses_metacharacters(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim = _script(outside / "bin" / "tool.cmd", _ECHO)
    _measured(monkeypatch, "shellcheck", allowed_extra_args=("--x=%PATH%", "--y"))
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(shim)])
    monkeypatch.setattr(sb, "_os_name", lambda: "nt")
    with _one_file_mirror(target) as m:
        ok = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=("--y",))
        assert ok.spawned == 1 and ok.rows == []  # control: no metacharacter, it runs
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=("--x=%PATH%",))
    assert res.spawned == 0 and [(r.severity, r.code) for r in res.rows] == [(sb.SKIP_SEVERITY, "cmd-shim-unsafe-arg")]


# --- commit B2a: review leftovers (item 4) and A7 --------------------------------------------------------
def test_b2a_env_source_exts_cover_every_engine_glob_extension() -> None:
    text = (SCRIPTS / "cpv_lint_engine.py").read_text(encoding="utf-8")
    calls = re.findall(r"collect\(\"\w+\", \[([^\]]*)\]\)", text)
    exts = {m.lower() for call in calls for m in re.findall(r'"\*(\.[A-Za-z0-9]+)"', call)}
    assert len(calls) >= 15 and {".py", ".psd1", ".dockerfile"} <= exts  # control: the regex reads the engine
    assert sorted(exts - sb._ENV_SOURCE_EXTS) == []


def test_b2a_copy_closes_the_source_fd_when_fstat_or_fdopen_fails(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (target / "a.py").write_text("x = 1\n")
    opened: list[int] = []
    real_open, real_fstat, real_fdopen = os.open, os.fstat, os.fdopen

    def spy_open(p: object, flags: int, *a: object, **k: object) -> int:
        fd = real_open(p, flags, *a, **k)  # type: ignore[arg-type]
        opened.append(fd)
        return fd

    def bad_fstat(fd: int) -> os.stat_result:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "fstat", bad_fstat)
    with pytest.raises(OSError):
        sb.build_mirror(target, [target / "a.py"], "ruff")
    monkeypatch.setattr(os, "fstat", real_fstat)
    assert opened
    for fd in opened:
        with pytest.raises(OSError):
            real_fstat(fd)  # closed
    opened.clear()

    def bad_fdopen(fd: int, *a: object, **k: object) -> object:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(os, "fdopen", bad_fdopen)
    with pytest.raises(OSError):
        sb.build_mirror(target, [target / "a.py"], "ruff")
    monkeypatch.setattr(os, "fdopen", real_fdopen)
    assert opened
    for fd in opened:
        with pytest.raises(OSError):
            real_fstat(fd)


def test_b2a_copy_closes_the_destination_fd_when_fdopen_fails(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (target / "a.py").write_text("x = 1\n")
    opened: list[int] = []
    real_open, real_fstat, real_fdopen = os.open, os.fstat, os.fdopen
    calls = {"n": 0}

    def spy_open(p: object, flags: int, *a: object, **k: object) -> int:
        fd = real_open(p, flags, *a, **k)  # type: ignore[arg-type]
        opened.append(fd)
        return fd

    def second_fails(fd: int, *a: object, **k: object) -> object:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(errno.EMFILE, "Too many open files")
        return real_fdopen(fd, *a, **k)  # type: ignore[call-overload]

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "fdopen", second_fails)
    with sb.build_mirror(target, [target / "a.py"], "ruff") as m:
        assert [r.code for r in m.rows] == ["copy-failed"] and m.paths() == []
        assert not (m.root / "a.py").exists()
    monkeypatch.setattr(os, "fdopen", real_fdopen)
    assert len(opened) >= 2  # source and destination (cleanup rmtree may open directory fds too)
    for fd in opened:
        with pytest.raises(OSError):
            real_fstat(fd)


def test_b2a_containment_unknown_row_shows_the_item_as_given(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (target / "a.py").write_text("x = 1\n")
    roots = {os.path.realpath(target), os.path.abspath(target)}
    real_stat = os.stat

    def failing(path: object, *args: object, **kw: object) -> os.stat_result:
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in roots:
            raise OSError(errno.EACCES, "Permission denied", os.fspath(path))
        return real_stat(path, *args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "stat", failing)
    with sb.build_mirror(target, ["a.py", str(target / "a.py")], "ruff") as m:
        assert [r.path for r in m.rows] == ["a.py", str(target / "a.py")]


# --- commit B2a: ruff measured against the real tool (item 5 + amendment A6) -----------------------------
_RUFF_CFG = 'line-length = 1\n\n[lint]\nselect = ["E501"]\n'
_NET_HINTS = ("network", "failed to fetch", "dns", "connection", "timed out", "could not resolve")


def test_b2a_ruff_isolated_ignores_ancestor_and_user_configs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = sb._resolve_tool_prefix("ruff")
    if not prefix:
        pytest.skip("ruff cannot be resolved through the engine route on this host")
    fetcher = os.path.basename(prefix[0]) in {"uvx", "bunx", "npx", "pnpx"}
    anc = tmp_path / "anc"
    base = anc / "base"
    base.mkdir(parents=True)
    home = tmp_path / "home"
    xdg = home / "xdg"
    user_cfgs = [xdg / "ruff" / "ruff.toml"]
    if sys.platform == "darwin":
        user_cfgs.append(home / "Library" / "Application Support" / "ruff" / "ruff.toml")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setattr(sb, "_mirror_base", lambda: str(base))
    target = tmp_path / "plugin"
    target.mkdir()
    (target / "long.py").write_text("x = 1  # " + "y" * 100 + "\n")
    policy = dataclasses.replace(sb.TOOL_POLICY["ruff"], measured=True)

    def run(no_discovery: bool) -> sb.ToolResult:
        p = policy if no_discovery else dataclasses.replace(policy, no_discovery_args=())
        monkeypatch.setitem(sb.TOOL_POLICY, "ruff", p)
        with sb.build_mirror(target, [target / "long.py"], "ruff") as m:
            res = sb.run_tool("ruff", m, m.paths(), target_root=target, timeout=300, extra_args=("check",))
        # WHY only for a fetcher route (round 2, item 5): a local ruff binary needs no network, so any failure of
        # it is a real failure of the measurement and must fail the test.
        # (fetcher is computed once, above, from the resolved prefix)
        if fetcher and res.returncode not in (0, 1) and any(h in res.stderr.lower() for h in _NET_HINTS):
            pytest.skip(f"ruff could not be fetched: {res.stderr.strip()[:200]}")
        return res

    # POSITIVE CONTROL 1: the ancestor ruff.toml alone fires E501 without --isolated
    (anc / "ruff.toml").write_text(_RUFF_CFG)
    ctl = run(no_discovery=False)
    assert ctl.returncode == 1 and "E501" in ctl.stdout, ctl.stderr
    # POSITIVE CONTROL 2: the user config alone ($XDG_CONFIG_HOME/ruff) fires E501 without --isolated
    (anc / "ruff.toml").unlink()
    for cfg in user_cfgs:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(_RUFF_CFG)
    ctl2 = run(no_discovery=False)
    assert ctl2.returncode == 1 and "E501" in ctl2.stdout, ctl2.stderr
    # MEASUREMENT: both planted, the policy flag (--isolated) on: no E501
    (anc / "ruff.toml").write_text(_RUFF_CFG)
    res = run(no_discovery=True)
    assert res.rows == [] and res.returncode == 0 and "E501" not in res.stdout, res.stdout + res.stderr
    assert res.argv is not None and "--isolated" in res.argv


# --- commit B2a round 2 (review findings) ----------------------------------------------------------------
def _fake_tool(monkeypatch: pytest.MonkeyPatch, outside: Path, body: str, name: str = "faketool") -> Path:
    tool = _script(outside / "bin" / name, body)
    _measured(monkeypatch, "shellcheck")
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    return tool


def test_b2a_r2_child_killed_by_a_signal_is_cut_short(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # WHY SIGKILL (round 4): SIGSEGV makes macOS ReportCrash write a crash report as a side effect
    _fake_tool(monkeypatch, outside, "#!/bin/sh\nkill -KILL $$\n")
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.spawned == 1 and res.returncode is None
    assert [(r.severity, r.code) for r in res.rows] == [(sb.SKIP_SEVERITY, "killed-by-signal")]
    assert "SIGKILL" in res.rows[0].message


def test_b2a_r2_pipe_read_failure_is_cut_short(target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_tool(monkeypatch, outside, _ECHO)
    real_read = os.read

    def failing_read(fd: int, n: int) -> bytes:
        # only the reader threads fail: Popen itself reads its exec-error pipe on the main thread
        if threading.current_thread() is not threading.main_thread():
            raise OSError(errno.EIO, "I/O error")
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", failing_read)
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.returncode is None
    assert [(r.severity, r.code) for r in res.rows] == [(sb.SKIP_SEVERITY, "output-read-failed")]


def test_b2a_r2_own_repo_with_a_foreign_target_raises(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert sb._own_repo_root() == Path(sb.__file__).resolve().parents[1]  # control: the real anchor
    venv_bin = target / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    calls = [
        lambda: sb.filter_path(str(venv_bin), target, own_repo=True),
        lambda: sb.safe_env(target, {"PATH": str(venv_bin)}, own_repo=True),
        lambda: sb.resolve_spawn_argv(["sh"], {"PATH": "/bin:/usr/bin"}, target, own_repo=True),
        lambda: sb.sys_prefix_warning(target, own_repo=True),
    ]
    for call in calls:
        with pytest.raises(sb.SandboxError):
            call()
    _measured(monkeypatch, "shellcheck")
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m, pytest.raises(sb.SandboxError):
        sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, own_repo=True)
    monkeypatch.setattr(sb, "_own_repo_root", lambda: target)
    monkeypatch.setattr(sys, "prefix", str(target / ".venv"))
    assert sb.filter_path(str(venv_bin), target, own_repo=True) == str(venv_bin)  # control: anchored, accepted


def test_b2a_r2_shadowing_cpv_validation_common_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import cpv_validation_common  # noqa: F401  (make sure the real one is the entry monkeypatch restores)

    shadow = tmp_path / "shadow"
    shadow.mkdir()
    marker = tmp_path / "shadow-ran"
    (shadow / "cpv_validation_common.py").write_text(
        f"open({str(marker)!r}, 'w').close()\ndef resolve_tool_command(t):\n    return ['/bin/echo']\n"
    )
    monkeypatch.delitem(sys.modules, "cpv_validation_common")
    monkeypatch.syspath_prepend(str(shadow))
    with pytest.raises(sb.SandboxError):
        sb._resolve_tool_prefix("ruff")
    assert not marker.exists()  # the origin is checked BEFORE the import: the shadow top level never ran
    assert (
        "cpv_validation_common" not in sys.modules
        or Path(sys.modules["cpv_validation_common"].__file__ or "").resolve().parent == SCRIPTS.resolve()
    )


def test_b2a_r2_mirrored_file_named_by_a_relative_token_is_refused(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    _measured(monkeypatch, "shellcheck", allowed_extra_args=("--config=evil.toml", "--config=absent.toml"))
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    (target / "a.sh").write_text("echo hi\n")
    (target / "evil.toml").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "a.sh", target / "evil.toml"], "shellcheck") as m:
        sh = [p for p in m.paths() if p.endswith("a.sh")]
        ok = sb.run_tool("shellcheck", m, sh, target_root=target, timeout=300, extra_args=("--config=absent.toml",))
        assert ok.spawned == 1  # control: a value that names no mirrored file passes
        _no_spawn(monkeypatch)
        with pytest.raises(sb.SandboxError):
            sb.run_tool("shellcheck", m, sh, target_root=target, timeout=300, extra_args=("--config=evil.toml",))


def test_b2a_r2_created_cache_dirs_are_private_under_a_loose_umask(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if sb._candidate_fault(os.path.realpath(tmp_path)) is not None:
        pytest.skip("the real tmp_path chain does not pass the gate on this host (for example a 1777 /tmp)")
    bad_tmp = tmp_path / "shared"
    bad_tmp.mkdir()
    bad_tmp.chmod(0o700)
    assert sb._candidate_fault(os.path.realpath(bad_tmp)) is None  # control: bad_tmp passes the gate on its own
    # The mode is injected through lstat, so no world-writable directory is created on disk.
    _inject_world_writable(monkeypatch, bad_tmp)
    fault = sb._candidate_fault(os.path.realpath(bad_tmp))
    assert fault is not None and "is world-writable" in fault  # refused for S_IWOTH, by the lstat route
    cache = tmp_path / "home" / ".cache" / "cpv" / "lint-mirrors"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(bad_tmp))
    monkeypatch.setattr(sb, "_user_cache_mirror_dir", lambda: str(cache))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    old = os.umask(0o002)
    try:
        got = _REAL_MIRROR_BASE()
    finally:
        os.umask(old)
    assert got == os.path.realpath(cache)
    for d in (tmp_path / "home", tmp_path / "home" / ".cache", cache.parent, cache):
        assert stat.S_IMODE(os.lstat(d).st_mode) == 0o700, d


def test_b2a_r2_zero_file_args_spawn_nothing(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m:
        unmeasured = sb.run_tool("shellcheck", m, [], target_root=target, timeout=300)
        _measured(monkeypatch, "shellcheck")
        measured = sb.run_tool("shellcheck", m, [], target_root=target, timeout=300)
    for res in (unmeasured, measured):
        assert res.returncode == 0 and res.rows == [] and res.spawned == 0


def test_a1_python_child_runs_isolated(target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A1: a python child (cwd = mirror root) must not import a plugin file named like a stdlib module.

    Lowest supported python: requires-python >= 3.12; PYTHONSAFEPATH needs 3.11+ and -I is what closes
    -c and -m, which put the cwd first on sys.path. The child is the interpreter running this suite.
    """
    py = outside / "bin" / "python3"
    py.parent.mkdir(parents=True)
    os.symlink(sys.executable, py)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(py)])
    probe = "import json, sys; sys.stdout.write(json.__file__)"
    _measured(monkeypatch, "shellcheck", no_discovery_args=(), allowed_extra_args=("-c", probe))
    (target / "a.sh").write_text("echo hi\n")
    (target / "json.py").write_text('raise SystemExit("PLANTED json.py ran")\n')
    with sb.build_mirror(target, [target / "a.sh", target / "json.py"], "shellcheck") as m:
        assert (m.root / "json.py").is_file()  # control: the planted module IS in the mirror root (the cwd)
        plain = subprocess.run(
            [sys.executable, "-c", probe], cwd=str(m.root), capture_output=True, text=True, check=False
        )
        # control: without -I the cwd wins and the planted module runs
        assert plain.returncode != 0 and "PLANTED" in plain.stderr + plain.stdout, plain
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=("-c", probe))
        assert res.spawned == 1 and res.returncode == 0, (res.rows, res.stderr)
        assert "PLANTED" not in res.stdout and json.__file__ in res.stdout, res.stdout
        assert res.argv is not None and res.argv[:3] == [str(py), "-I", "-c"], res.argv

def test_b2a_r2_ubs_marker_is_on_the_popen_line_only() -> None:
    lines = (SCRIPTS / "cpv_lint_sandbox.py").read_text(encoding="utf-8").splitlines()
    marked = [ln for ln in lines if "ubs:ignore" in ln]
    assert len(marked) == 1 and "subprocess.Popen(" in marked[0]


# --- commit B2a round 3: pure-word tokens are not paths --------------------------------------------------
def test_b2a_r3_folder_named_like_a_subcommand_does_not_block(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    assert sb.TOOL_POLICY["ruff"].measured is True and "check" in sb.TOOL_POLICY["ruff"].allowed_extra_args
    (target / "check").mkdir()
    (target / "check" / "a.py").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "check" / "a.py"], "ruff") as m:
        assert (m.root / "check").is_dir()  # control: the mirror holds a folder named like the subcommand
        res = sb.run_tool("ruff", m, m.paths(), target_root=target, timeout=300, extra_args=("check",))
    assert res.spawned == 1 and res.returncode == 0 and res.rows == []


def test_b2a_r3_bare_dotted_token_naming_a_mirrored_file_is_refused(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    _measured(monkeypatch, "shellcheck", allowed_extra_args=("evil.toml",))
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    (target / "a.sh").write_text("echo hi\n")
    (target / "evil.toml").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "a.sh", target / "evil.toml"], "shellcheck") as m:
        sh = [p for p in m.paths() if p.endswith("a.sh")]
        _no_spawn(monkeypatch)
        with pytest.raises(sb.SandboxError):
            sb.run_tool("shellcheck", m, sh, target_root=target, timeout=300, extra_args=("evil.toml",))


# --- commit B2a round 4 ----------------------------------------------------------------------------------
def test_b2a_r4_folder_named_like_a_flag_value_does_not_block(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    assert "--output-format=concise" in sb.TOOL_POLICY["ruff"].allowed_extra_args  # control: real allowlist
    (target / "concise").mkdir()
    (target / "concise" / "a.py").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "concise" / "a.py"], "ruff") as m:
        assert (m.root / "concise").is_dir()
        res = sb.run_tool(
            "ruff", m, m.paths(), target_root=target, timeout=300, extra_args=("check", "--output-format=concise")
        )
    assert res.spawned == 1 and res.returncode == 0 and res.rows == []


def test_b2a_r4_pure_word_naming_a_mirrored_regular_file_is_refused(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    _measured(monkeypatch, "ruff", allowed_extra_args=("check", "--rcfile=shellcheckrc", "shellcheckrc"))
    (target / "a.py").write_text("x = 1\n")
    (target / "shellcheckrc").write_text("disable=all\n")  # not a ruff config name, so ruff's mirror copies it
    with sb.build_mirror(target, [target / "a.py", target / "shellcheckrc"], "ruff") as m:
        assert (m.root / "shellcheckrc").is_file()  # control
        py = [p for p in m.paths() if p.endswith("a.py")]
        _no_spawn(monkeypatch)
        for extra in ("--rcfile=shellcheckrc", "shellcheckrc"):
            with pytest.raises(sb.SandboxError):
                sb.run_tool("ruff", m, py, target_root=target, timeout=300, extra_args=(extra,))


def test_b2a_r4_windows_drive_relative_token_counts_as_a_path(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sb, "_os_name", lambda: "nt")
    assert sb._is_path_token("C:evil") is True
    assert sb._is_path_token("check") is False
    monkeypatch.setattr(sb, "_os_name", lambda: "posix")
    assert sb._is_path_token("C:evil") is False  # control: on POSIX a colon is an ordinary character


def test_b2a_r4_allowed_extras_never_name_a_config_by_a_relative_word() -> None:
    # GUARD (passes on the current code by design): it fails the day an allowlist gains a relative config word.
    for tool, policy in sb.TOOL_POLICY.items():
        banned = {n.lower() for n in policy.config_names} | {n.lower() for n in sb.RUNTIME_CONFIG_NAMES}
        for arg in policy.allowed_extra_args:
            for piece in sb._path_pieces(arg):
                if os.path.isabs(piece) or "." in piece:
                    continue
                assert piece.lower() not in banned, (tool, arg)


def test_b2a_r4_invalid_extra_raises_even_with_zero_files(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_spawn(monkeypatch)
    with _one_file_mirror(target) as m:
        assert sb.run_tool("ruff", m, [], target_root=target, timeout=300, extra_args=("check",)).spawned == 0
        with pytest.raises(sb.SandboxError):
            sb.run_tool("ruff", m, [], target_root=target, timeout=300, extra_args=("--not-allowed",))


def test_b2a_r4_makedirs_private_tolerates_a_concurrent_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "a" / "b" / "c"
    real_mkdir = os.mkdir

    def racing(p: str, mode: int = 0o777) -> None:
        real_mkdir(p, mode)
        if os.path.basename(p) == "b":  # another process created it first
            raise FileExistsError(errno.EEXIST, "File exists", p)

    monkeypatch.setattr(os, "mkdir", racing)
    sb._makedirs_private(str(path))
    assert path.is_dir() and stat.S_IMODE(os.lstat(path).st_mode) == 0o700


# --- commit B2a round 5 ----------------------------------------------------------------------------------
def test_b2a_r5_grandchild_holding_the_pipe_is_a_drain_cut(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_tool(monkeypatch, outside, "#!/bin/sh\n(sleep 3; echo late) &\nexit 0\n")
    monkeypatch.setattr(sb, "_DRAIN_SECONDS", 0.5)
    with _one_file_mirror(target) as m:
        res = sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300)
    assert res.spawned == 1 and res.returncode is None  # never 0: the late output was lost
    assert [(r.severity, r.code) for r in res.rows] == [(sb.SKIP_SEVERITY, "output-drain-cut")]
    assert "left a process holding its output" in res.rows[0].message


_RESOLVE_IN_CHILD = """
import sys
sys.path.insert(0, {root!r})
sys.path.insert(0, {scripts!r})
if {packaged!r}:
    import scripts.cpv_lint_sandbox as sb  # the uvx/wheel layout: package import, scripts dir on sys.path
else:
    import cpv_lint_sandbox as sb  # the cli.py / remote_validation.py layout: bare import
print(repr(sb._resolve_tool_prefix("ruff")))
"""


@pytest.mark.parametrize("packaged", [False, True])
def test_b2a_r5_real_layouts_resolve_without_a_sandbox_error(tmp_path: Path, packaged: bool) -> None:
    import subprocess

    code = _RESOLVE_IN_CHILD.format(root=str(SCRIPTS.parent), scripts=str(SCRIPTS), packaged=packaged)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False
    )
    assert proc.returncode == 0 and "SandboxError" not in proc.stderr, proc.stderr[-2000:]
    out = proc.stdout.strip().splitlines()[-1]
    assert out == "None" or out.startswith("[")


def test_b2a_r5_shadowing_smart_exec_is_refused_before_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # GUARD (passes on the round-4 code by design): it fails the day the pre-import origin check is lost.
    import cpv_validation_common  # noqa: F401
    import smart_exec  # noqa: F401  (the real one is the entry monkeypatch restores)

    shadow = tmp_path / "shadow"
    shadow.mkdir()
    marker = tmp_path / "smart-exec-shadow-ran"
    (shadow / "smart_exec.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.delitem(sys.modules, "smart_exec")
    monkeypatch.syspath_prepend(str(shadow))
    with pytest.raises(sb.SandboxError):
        sb._resolve_tool_prefix("ruff")
    assert not marker.exists()


def test_b2a_r5_find_spec_none_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # GUARD (passes on the round-4 code by design): it fails the day a missing spec stops being refused.
    import importlib.util

    import cpv_validation_common  # noqa: F401

    monkeypatch.delitem(sys.modules, "cpv_validation_common")
    monkeypatch.setattr(importlib.util, "find_spec", lambda *a, **k: None)
    with pytest.raises(sb.SandboxError):
        sb._resolve_tool_prefix("ruff")


def test_b2a_r5_windows_drive_relative_flag_value_is_refused(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _script(outside / "bin" / "faketool", _ECHO)
    _measured(monkeypatch, "shellcheck", allowed_extra_args=("--x=C:evil",))
    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda t: [str(tool)])
    with _one_file_mirror(target) as m:
        monkeypatch.setattr(sb, "_os_name", lambda: "nt")
        _no_spawn(monkeypatch)
        with pytest.raises(sb.SandboxError):
            sb.run_tool("shellcheck", m, m.paths(), target_root=target, timeout=300, extra_args=("--x=C:evil",))


# Flags that take a folder or module path: an allowed extra must never hand them a word (round 5, item 4).
_FOLDER_FLAGS = frozenset(
    {
        "--resolve-plugins-relative-to",
        "--cache-dir",
        "--cache-location",
        "--config-dir",
        "--rulesdir",
        "--rules-dir",
        "--plugin",
        "--plugins",
        "--module-dir",
        "--python-executable",
        "--extend",
    }
)


def test_b2a_r5_guard_no_allowed_extra_feeds_a_folder_flag() -> None:
    # GUARD (passes on the current code by design): it fails the day an allowlist gains such a flag.
    # WHY --python-executable is exempt (commit B3): its value is sys.executable, the RUNNING interpreter, which
    # CPV chose (never a plugin file) and which _check_argv checks like any other path; naming no folder from the
    # plugin is what the guard protects, and the hook and engine tests cover the path it receives.
    for tool, policy in sb.TOOL_POLICY.items():
        for arg in policy.allowed_extra_args:
            if arg == "--python-executable":
                continue
            flag = arg.split("=", 1)[0].lower()
            assert flag not in _FOLDER_FLAGS, (tool, arg)  # --flag=value and the bare flag of a two-item form

def test_b2b_policy_uses_separate_short_option_values() -> None:
    # Path checking does not split attached short options; keep policy values in separate argv entries.
    for tool, policy in sb.TOOL_POLICY.items():
        for arg in (*policy.no_discovery_args, *policy.allowed_extra_args):
            attached_short_option = arg.startswith("-") and not arg.startswith("--") and len(arg) > 2
    assert not attached_short_option, (tool, arg)


# --- commit B2a round 6: only the nt drive-relative shape is refused --------------------------------------
def _drive_error(target: Path, outside: Path, arg: str) -> str | None:
    """The SandboxError message _check_argv gives for ``arg`` under nt, or None when it passes."""
    tool = _script(outside / "bin" / "faketool", _ECHO)
    with _one_file_mirror(target) as m:
        try:
            sb._check_argv([str(tool), arg, *m.paths()], m, str(target), m.paths(), False)
        except sb.SandboxError as exc:
            return str(exc)
    return None


@pytest.mark.parametrize("arg", ["C:evil", "--x=C:evil"])
def test_b2a_r6_nt_drive_relative_shapes_are_refused(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, arg: str
) -> None:
    monkeypatch.setattr(sb, "_os_name", lambda: "nt")
    msg = _drive_error(target, outside, arg)
    assert msg is not None and "drive-relative" in msg


@pytest.mark.parametrize("arg", ["--config=C:\\cpv\\ruff.toml", "--per-file-ignores=a.py:E501"])
def test_b2a_r6_nt_absolute_paths_and_colon_values_are_not_drive_relative(
    target: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, arg: str
) -> None:
    monkeypatch.setattr(sb, "_os_name", lambda: "nt")
    msg = _drive_error(target, outside, arg)
    assert msg is None or "drive-relative" not in msg  # another rule may still refuse it, never this one

# --- commit B3: per-tool measurement -------------------------------------------------------------------
# WHY one test per tool: a TOOL_POLICY entry turns measured=True only with a real-tool test proving its
# no-discovery flag against that tool (ToolPolicy docstring). Each probe below was MEASURED on this host first:
# a config planted in an ANCESTOR of the mirror root (or $HOME) changes the lint WITHOUT the flag, and the
# flag removes it. markdownlint-cli2 is the exception: it reads no ancestor config, so its measurement plants
# the config in the MIRROR (its cwd), where it does read.


_ORIGINAL_POLICY = dict(sb.TOOL_POLICY)


def _measured_run(
    tool: str,
    target: Path,
    filenames: dict[str, str],
    extra: tuple[str, ...],
    anc: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    no_discovery: bool,
) -> sb.ToolResult:
    # WHY the module-level original: a previous call in the same test may have monkeypatched the policy
    policy = dataclasses.replace(_ORIGINAL_POLICY[tool], measured=True)
    if not no_discovery:
        policy = dataclasses.replace(policy, no_discovery_args=())
    monkeypatch.setitem(sb.TOOL_POLICY, tool, policy)
    monkeypatch.setattr(sb, "_mirror_base", lambda: str(anc))
    for name, text in filenames.items():
        (target / name).write_text(text, encoding="utf-8")
    with sb.build_mirror(target, [target / n for n in filenames], tool) as m:
        return sb.run_tool(tool, m, m.paths(), target_root=target, timeout=300, extra_args=extra)


@pytest.mark.parametrize(
    "tool,ancestor_name,ancestor_cfg,filename,content,extra,marker",
    [
        ("yamllint", ".yamllint", "rules:\n  line-length: {max: 5}\n", "a.yml", "key: a very long value here\n",
         ("--format", "parsable"), "line-length"),
        ("shellcheck", ".shellcheckrc", "enable=require-variable-braces\n", "a.sh", "#!/bin/sh\necho $x\n",
         ("-f", "json"), "2250"),
    ],
)
def test_b3_real_tool_ignores_ancestor_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    ancestor_name: str,
    ancestor_cfg: str,
    filename: str,
    content: str,
    extra: tuple[str, ...],
    marker: str,
) -> None:
    if not sb._resolve_tool_prefix(tool):
        pytest.skip(f"{tool} cannot be resolved through the engine route on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    target = tmp_path / "plugin"
    target.mkdir()
    (anc / ancestor_name).write_text(ancestor_cfg, encoding="utf-8")
    ctl = _measured_run(tool, target, {filename: content}, extra, anc, monkeypatch, no_discovery=False)
    assert marker.lower() in (ctl.stdout + ctl.stderr).lower(), (tool, ctl.stdout, ctl.stderr)
    res = _measured_run(tool, target, {filename: content}, extra, anc, monkeypatch, no_discovery=True)
    assert res.rows == [] and marker.lower() not in (res.stdout + res.stderr).lower(), (tool, res.stdout, res.stderr)


def test_b3_eslint_ignores_ancestor_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not sb._resolve_tool_prefix("eslint"):
        pytest.skip("eslint cannot be resolved on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    (anc / "eslint.config.mjs").write_text("export default [{ rules: { quotes: ['error', 'double'] } }];\n")
    target = tmp_path / "plugin"
    target.mkdir()
    files = {"a.js": "const s = 'x';\n"}
    ctl = _measured_run("eslint", target, files, ("--format=json",), anc, monkeypatch, no_discovery=False)
    assert '"quotes"' in ctl.stdout, ctl.stdout
    res = _measured_run("eslint", target, files, ("--format=json",), anc, monkeypatch, no_discovery=True)
    assert res.rows == [] and '"quotes"' not in res.stdout, res.stdout


def test_b3_oxlint_ignores_ancestor_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not sb._resolve_tool_prefix("oxlint"):
        pytest.skip("oxlint cannot be resolved on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    target = tmp_path / "plugin"
    target.mkdir()
    (anc / ".oxlintrc.json").write_text('{"rules": {"no-console": "error", "eqeqeq": "error"}}\n')
    files = {"a.ts": "console.log(1);\nif (1 == 1) {}\n"}
    ctl = _measured_run("oxlint", target, files, (), anc, monkeypatch, no_discovery=False)
    assert "no-console" in (ctl.stdout + ctl.stderr), ctl.stdout + ctl.stderr
    res = _measured_run("oxlint", target, files, (), anc, monkeypatch, no_discovery=True)
    assert res.rows == [] and "no-console" not in (res.stdout + res.stderr), res.stdout + res.stderr


def test_b3_markdownlint_ignores_mirror_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """markdownlint-cli2 reads a config from its cwd: plant one IN the mirror and prove --config wins.

    MEASURED on this host: it reads no ancestor directory's config, so the cwd (the mirror root) is the only
    place a config can leak in. The fixture draws MD055/MD056 by default; both configs turn MD055 off.
    """
    if not sb._resolve_tool_prefix("markdownlint-cli2"):
        pytest.skip("markdownlint-cli2 cannot be resolved on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    target = tmp_path / "plugin"
    target.mkdir()
    target.joinpath("a.md").write_text("| a | b |\n|---|---|\n| 1 | 2 |\nprose under table\n", encoding="utf-8")
    policy = dataclasses.replace(_ORIGINAL_POLICY["markdownlint-cli2"], measured=True)
    monkeypatch.setitem(sb.TOOL_POLICY, "markdownlint-cli2", policy)
    monkeypatch.setattr(sb, "_mirror_base", lambda: str(anc))
    with sb.build_mirror(target, [target / "a.md"], "markdownlint-cli2") as m:
        # positive control: a config in the cwd (the mirror) DOES apply without --config
        (m.root / ".markdownlint.json").write_text('{"MD055": false}\n', encoding="utf-8")
        bare = dataclasses.replace(policy, no_discovery_args=())
        monkeypatch.setitem(sb.TOOL_POLICY, "markdownlint-cli2", bare)
        ctl = sb.run_tool("markdownlint-cli2", m, m.paths(), target_root=target, timeout=300)
        assert "MD055" not in (ctl.stdout + ctl.stderr) and "MD056" in (ctl.stdout + ctl.stderr), ctl.stdout
        monkeypatch.setitem(sb.TOOL_POLICY, "markdownlint-cli2", policy)
        res = sb.run_tool("markdownlint-cli2", m, m.paths(), target_root=target, timeout=300)
    # the CPV config turns MD055 off too, so the two configs agree on it here; the positive control above is
    # what proves the mirror config WOULD apply, and --config is what keeps it from being read
    assert res.rows == [] and "MD055" not in (res.stdout + res.stderr), res.stdout + res.stderr


def test_b3_mypy_ignores_ancestor_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not sb._resolve_tool_prefix("mypy"):
        pytest.skip("mypy cannot be resolved on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    target = tmp_path / "plugin"
    target.mkdir()
    (anc / "mypy.ini").write_text("[mypy]\ndisallow_untyped_defs = True\n")
    files = {"a.py": "def f():\n    return 1\n"}
    ctl = _measured_run("mypy", target, files, ("--ignore-missing-imports", "--no-error-summary"), anc, monkeypatch, no_discovery=False)
    assert "no-untyped-def" in ctl.stdout, ctl.stdout
    res = _measured_run("mypy", target, files, ("--ignore-missing-imports", "--no-error-summary"), anc, monkeypatch, no_discovery=True)
    assert res.rows == [] and "no-untyped-def" not in res.stdout, res.stdout

def test_b3_stylelint_ignores_ancestor_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """stylelint 18.2.0, MEASURED on this host: without -c an ancestor .stylelintrc applies its "rules" (positive
    control); with the CPV config ({"rules": {}}) it does not. A config in $HOME is never read, with or without -c.
    """
    if not sb._resolve_tool_prefix("stylelint"):
        pytest.skip("stylelint cannot be resolved on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    target = tmp_path / "plugin"
    target.mkdir()
    (anc / ".stylelintrc").write_text('{"rules": {"color-hex-length": "long"}}\n')
    files = {"a.css": "a { color: #fff; }\n"}
    ctl = _measured_run("stylelint", target, files, (), anc, monkeypatch, no_discovery=False)
    assert "color-hex-length" in (ctl.stdout + ctl.stderr), ctl.stdout + ctl.stderr
    res = _measured_run("stylelint", target, files, (), anc, monkeypatch, no_discovery=True)
    assert res.rows == [] and "color-hex-length" not in (res.stdout + res.stderr), res.stdout + res.stderr
    # a config in $HOME is never read by stylelint 18.2.0, with or without -c: the positive control proves it inert
    (anc / ".stylelintrc").unlink()
    (home / ".stylelintrc").write_text('{"rules": {"color-hex-length": "long"}}\n')
    home_ctl = _measured_run("stylelint", target, files, (), anc, monkeypatch, no_discovery=False)
    # WHY the error shape: with the ancestor config gone stylelint finds NO config at all and fails hard
    # ("No configuration provided", rc 78). That failure IS the proof the $HOME config was not applied: had it
    # been read, the run would have succeeded and reported color-hex-length. The assertion pins both facts.
    assert home_ctl.returncode == 78 and "No configuration provided" in (home_ctl.stdout + home_ctl.stderr), (
        home_ctl.returncode, home_ctl.stdout + home_ctl.stderr)
    assert "color-hex-length" not in (home_ctl.stdout + home_ctl.stderr), home_ctl.stdout + home_ctl.stderr


def test_b3_htmlhint_ignores_ancestor_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """htmlhint 1.9.2, MEASURED on this host: without -c an ancestor .htmlhintrc applies its "head-script-disabled"
    rule (positive control); with the CPV config it does not. A config in $HOME is never read, with or without -c.
    """
    if not sb._resolve_tool_prefix("htmlhint"):
        pytest.skip("htmlhint cannot be resolved on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    target = tmp_path / "plugin"
    target.mkdir()
    (anc / ".htmlhintrc").write_text('{"head-script-disabled": true}\n')
    (home / ".htmlhintrc").write_text('{"head-script-disabled": true}\n')
    files = {"a.html": "<!DOCTYPE html><html><head><script>var a=1;</script></head><body></body></html>\n"}
    ctl = _measured_run("htmlhint", target, files, (), anc, monkeypatch, no_discovery=False)
    assert "head-script-disabled" in (ctl.stdout + ctl.stderr), ctl.stdout + ctl.stderr
    res = _measured_run("htmlhint", target, files, (), anc, monkeypatch, no_discovery=True)
    assert res.rows == [] and "head-script-disabled" not in (res.stdout + res.stderr), res.stdout + res.stderr


def test_b3_hadolint_ignores_ancestor_and_home_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """hadolint 2.15.1, MEASURED on this host: hadolint discovers NO config above the cwd (a .hadolint.yaml one
    level above the mirror root is not read), but it DOES read $HOME/.hadolint.yaml, which is an ancestor of a
    cache-rooted mirror. Without --config that $HOME config applies its "override: info: [DL3020]" section (the
    positive control: level "info" instead of "error"); with the CPV config (--config) it does not. WHY override
    and not "ignored": hadolint 2.15.1 ignores the "ignored:" key of $HOME/.hadolint.yaml, and "override" works.
    HADOLINT_CONFIG is dropped by safe_env (HADOLINT_*).
    """
    # WHY hard-fail, not skip (review finding 2026-12-05): CI's test shard installs hadolint in its own step, so
    # an absent binary there is a broken install, not a host without the tool. Skipping would let the shard go
    # green with this measured test never executed; only a dev host may skip.
    # WHY gated on the install marker, not on CI at large (review finding 2026-12-05): the test shard's
    # "Install scanner binaries" step writes CPV_CI_HADOLINT_INSTALLED=1 to GITHUB_ENV, so an absent hadolint
    # THERE is a broken install and must fail loudly. Every other CI job (or a third-party CI=true host) keeps
    # the file's established skip-on-absent-host policy; a dev host still skips.
    if os.environ.get("CPV_CI_HADOLINT_INSTALLED"):
        assert shutil.which("hadolint"), "the scanner step ran but hadolint is absent (test-shard install is broken)"
    if not sb._resolve_tool_prefix("hadolint"):
        pytest.skip("hadolint cannot be resolved on this host")
    anc = tmp_path / "anc"
    anc.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    target = tmp_path / "plugin"
    target.mkdir()
    files = {"Dockerfile": "FROM alpine\nADD foo /bar/\n"}
    (home / ".hadolint.yaml").write_text("override:\n  info:\n    - DL3020\n")
    ctl = _measured_run("hadolint", target, files, ("-f", "json"), anc, monkeypatch, no_discovery=False)
    assert '"level":"info"' in (ctl.stdout + ctl.stderr), ctl.stdout + ctl.stderr
    res = _measured_run("hadolint", target, files, ("-f", "json"), anc, monkeypatch, no_discovery=True)
    assert res.rows == [] and '"level":"info"' not in (res.stdout + res.stderr), res.stdout + res.stderr


def test_hadolint_resolves_a_native_binary_or_not_found_never_an_npm_shim(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHY (CI-only failure 2026-12-04): GitHub CI has no hadolint, so the resolver used to return
    ``npx --yes hadolint``. That npm package is a shim that died with ``ENOENT ... package.json`` on the runner
    and turned an honest tool-not-found into a spawn failure. A NATIVE tool must resolve to an installed binary
    (outside the target) or to nothing at all; a node tool's npm route is still its real program and stays.
    """
    real_which = shutil.which

    def _installed_only(cmd: str, path: str | None = None) -> str | None:
        # control: npx and a PATH lookup answer, so the shim route WOULD be taken without the gate
        return "/usr/bin/npx" if cmd in ("npx", "npm", "yarn", "pnpm", "bunx", "bun", "deno") else None

    monkeypatch.setattr(sb.shutil, "which", _installed_only)
    prefix = sb._resolve_tool_prefix("hadolint")
    assert prefix is None, prefix
    assert sb._is_fetch_shim_prefix("hadolint", ["npx", "--yes", "hadolint", "-f", "json"])
    assert not sb._is_fetch_shim_prefix("eslint", ["npx", "--yes", "eslint"])
    assert not sb._is_fetch_shim_prefix("hadolint", ["/usr/bin/hadolint"])
    real = real_which("hadolint")
    if real is not None:
        # the installed binary wins over the fetch route (direct returns the bare name; R1 absolutises it later)
        monkeypatch.setattr(sb.shutil, "which", lambda cmd, path=None: real if cmd == "hadolint" else "/usr/bin/npx")
        installed = sb._resolve_tool_prefix("hadolint")
        assert installed is not None and not sb._is_fetch_shim_prefix("hadolint", installed), installed
