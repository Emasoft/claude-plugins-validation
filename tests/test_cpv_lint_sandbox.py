#!/usr/bin/env python3
"""Unit tests for scripts/cpv_lint_sandbox.py (TRDD-Y633WUHQ stage 1, commit A).

Each test shows, first, that the thing refused or excluded really exists (positive control), then that the
sandbox refuses or excludes it. Environment values are never printed or asserted as strings: only named
variables are checked, as booleans.
"""

from __future__ import annotations

import ast
import configparser
import fnmatch
import json
import os
import shutil
import socket
import stat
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
    res = sb.resolve_spawn_argv(["faketool"], {"PATH": str(ok_tool.parent)}, target)
    assert res.status == "ok" and res.argv == [str(ok_tool)]
    warn = sb.sys_prefix_warning(target)
    assert warn is not None and warn.severity == "WARNING"
    assert sb.sys_prefix_warning(target, allow_compile=True) is None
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
    # sys.prefix inside the target stays (CPV's own environment)
    monkeypatch.setattr(sys, "prefix", str(target / ".venv"))
    (target / ".venv" / "bin").mkdir(parents=True)
    kept2 = sb.safe_env(target, {"PATH": os.pathsep.join([str(target / ".venv" / "bin"), str(target / "bin")])})
    assert kept2["PATH"] == str(target / ".venv" / "bin")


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


def test_mirror_excludes_denylisted_names_and_dirs(target: Path) -> None:
    listed = _plant(target)
    # control: everything exists in the target (13 or 14 files: a case-insensitive filesystem merges the two eslint names)
    assert len(listed) in (13, 14) and all(p.is_file() for p in listed)
    with sb.build_mirror(target, listed, "mixed") as m:
        got = sorted(os.path.relpath(p, m.root) for p in m.paths())
        assert got == ["a.py", "sub/ok.js"]
        assert len(m.excluded) == len(listed) - 2
        for banned in (".markdownlint.json", "pyproject.toml", ".shellcheckrc", "eslint.config.js", ".eslintrc.json"):
            assert not (m.root / banned).exists()
        assert not (m.root / "node_modules").exists() and not (m.root / ".venv").exists()
        assert m.rows == []
        assert (m.root / "a.py").read_bytes() == (target / "a.py").read_bytes()


def test_denylist_covers_engine_config_names() -> None:
    import cpv_lint_engine as cle

    names = {n for group in cle._LANG_CONFIG_FILENAMES.values() for n in group}
    assert ".markdownlint.json" in names and "package.json" in names  # control: the engine list is non-trivial
    missing = sorted(n for n in names if not sb.is_denied_file_name(n))
    assert missing == []
    for extra in (
        "eslint.config.ts",
        "eslint.config.mts",
        ".npmrc",
        ".yarnrc.yml",
        "bunfig.toml",
        "go.mod",
        "Cargo.toml",
        ".oxlintrc.json",
        ".markdownlint-cli2.mjs",
        ".markdownlintignore",
        ".stylelintrc.json",
        ".hadolint.yml",
    ):
        assert sb.is_denied_file_name(extra), extra
    assert not sb.is_denied_file_name("main.py") and not sb.is_denied_file_name("README.md")
    assert sb.is_denied_file_name("Eslint.Config.JS") and sb.is_denied_file_name("PACKAGE.JSON")  # case-folded


def test_mirror_symlink_rows(target: Path, outside: Path) -> None:
    (target / "a.py").write_text("x = 1\n")
    secret = outside / "secret.py"
    secret.write_text("SECRET = 1\n")
    os.symlink(target / "a.py", target / "in.py")
    os.symlink(secret, target / "out.py")
    assert (target / "in.py").is_symlink() and (target / "out.py").is_symlink()  # control
    with sb.build_mirror(target, [target / "in.py", target / "out.py", target / "a.py"], "sym") as m:
        assert sorted(r.path or "" for r in m.rows) == ["in.py", "out.py"]
        assert {r.code for r in m.rows} == {"symlink-skipped"}
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["a.py"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no mkfifo on this platform")
def test_mirror_fifo_row_does_not_hang(target: Path) -> None:
    fifo = target / "pipe.py"
    os.mkfifo(fifo)
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)  # control
    box: dict[str, sb.Mirror] = {}
    t = threading.Thread(target=lambda: box.update(m=sb.build_mirror(target, [fifo], "fifo")), daemon=True)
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
            with sb.build_mirror(d, [sock_path], "sock") as m:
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
        with sb.build_mirror(target, [p], "locked") as m:
            assert [r.code for r in m.rows] == ["unreadable"] and m.paths() == []
    finally:
        p.chmod(0o600)


def test_mirror_symlinked_directory_pointing_outside_gives_row(target: Path, outside: Path) -> None:
    (outside / "secret.py").write_text("SECRET = 1\n")
    os.symlink(outside, target / "linkdir")
    via_link = target / "linkdir" / "secret.py"
    assert via_link.read_text() == "SECRET = 1\n"  # control: reachable through the plugin path
    with sb.build_mirror(target, [via_link], "dirlink") as m:
        assert [r.code for r in m.rows] == ["path-outside-target"] and m.paths() == []
        assert not any("SECRET" in p.read_text() for p in _listed(m.root))


def test_mirror_realpath_outside_target_gives_row(target: Path, outside: Path) -> None:
    f = outside / "f.py"
    f.write_text("x = 1\n")
    with sb.build_mirror(target, [f], "outside") as m:
        assert [r.code for r in m.rows] == ["path-outside-target"] and m.paths() == []


def test_mirror_dedupes_by_realpath(target: Path) -> None:
    (target / "real").mkdir()
    (target / "real" / "a.py").write_text("x = 1\n")
    os.symlink("real", target / "alias")
    first, second = target / "alias" / "a.py", target / "real" / "a.py"
    assert first.read_text() == second.read_text()  # control: two listed paths, one file
    with sb.build_mirror(target, [first, second], "dedupe") as m:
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
    with sb.build_mirror(target, [target / "victim.py", target / "ok.py"], "swap") as m:
        assert swapped and (target / "victim.py").is_symlink()  # control: the swap really happened
        assert [r.code for r in m.rows] == ["symlink-skipped"]
        assert [os.path.relpath(p, m.root) for p in m.paths()] == ["ok.py"]  # the unswapped file still copies
        assert not any(b"OUTSIDE-SECRET" in p.read_bytes() for p in _listed(m.root))


def test_mirror_removed_in_finally_and_on_error(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (target / "a.py").write_text("x = 1\n")
    with sb.build_mirror(target, [target / "a.py"], "ctx") as m:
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
        sb.build_mirror(target, [target / "a.py"], "boom")
    assert made and not Path(made[0]).exists()


def test_mirror_refused_when_tempdir_is_inside_target(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inner = target / "tmp"
    inner.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(inner))
    with pytest.raises(sb.SandboxError):
        sb.build_mirror(target, [], "x")
    assert list(inner.iterdir()) == []  # the half-made mirror was removed


def test_mirror_prefix_is_sanitised(target: Path) -> None:
    with sb.build_mirror(target, [], "es/lint; rm -rf ..") as m:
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
    assert mine.parent != SCRIPTS.parent  # lives under scripts/cpv_lint_configs, not the repo root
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
