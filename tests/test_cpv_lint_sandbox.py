#!/usr/bin/env python3
"""Unit tests for scripts/cpv_lint_sandbox.py (TRDD-Y633WUHQ stage 1, commit A).

Each test shows, first, that the thing refused or excluded really exists (positive control), then that the
sandbox refuses or excludes it. Environment values are never printed or asserted as strings: only named
variables are checked, as booleans.
"""

from __future__ import annotations

import ast
import configparser
import errno
import fnmatch
import importlib.util
import json
import os
import re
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
    monkeypatch.setattr(tempfile, "tempdir", str(inner))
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
    assert not str(vfake).startswith(str(target))  # control: a text compare would call it outside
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
    monkeypatch.setattr(tempfile, "tempdir", str(variant / "tmp"))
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
    assert set(_EXPECTED_DROPPED) <= set(sb.DROPPED_ENV_VARS)  # a name removed from the module fails here
    assert set(_EXPECTED_PATTERNS) <= set(sb.DROPPED_ENV_PATTERNS)
    base = {name: "x" for name in (*_EXPECTED_DROPPED, *_PATTERN_SAMPLES)}
    keep = {"KEEP_ME": "y", "CARGO_TARGET_DIR": "z", "CARGO_HOME": "h", "RUSTUP_TOOLCHAIN": "t", "CGO": "c", "NPM": "n"}
    base.update(keep)
    assert all(name in base for name in _EXPECTED_DROPPED)  # control: they were all present
    env = sb.safe_env("/nonexistent-target", base)
    for name in (*_EXPECTED_DROPPED, *_PATTERN_SAMPLES):
        # CGO_ENABLED is dropped from the inherited env and then pinned to "0" by safe_env itself (F1)
        assert name not in env or (name == "CGO_ENABLED" and env[name] == "0"), name
        assert sb.is_dropped_env_name(name)
    for name in keep:  # not dropped: CARGO_HOME and RUSTUP_TOOLCHAIN wait for commit B2's rustfmt real-tool test
        assert env[name] == keep[name], name
        assert not sb.is_dropped_env_name(name)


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


def test_tool_policy_entries_are_consistent_with_the_env_drop_and_the_cpv_configs() -> None:
    cpv_flag_tools = {
        "mypy": "mypy",
        "eslint": "eslint",
        "oxlint": "oxlint",
        "markdownlint-cli2": "markdownlint",
        "yamllint": "yamllint",
        "rustfmt": "rustfmt",
    }
    for tool, policy in sb.TOOL_POLICY.items():
        assert all(isinstance(v, tuple) for v in (policy.config_names, policy.config_globs, policy.env_vars)), tool
        assert all(sb.is_dropped_env_name(v) for v in policy.env_vars), tool  # a tool option variable is dropped
        assert policy.config_globs == (), tool  # no tool of the table discovers its config by an open pattern
        assert isinstance(policy.measured, bool)
        # commit B1 spawns nothing, so no flag is measured; commit B2 flips an entry only with a real-tool test
        assert policy.measured is False, tool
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
