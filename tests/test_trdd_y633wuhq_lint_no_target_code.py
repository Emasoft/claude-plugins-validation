#!/usr/bin/env python3
"""TRDD-Y633WUHQ phase 1, round 2: RED tests - the CPV lint phase must never run code owned by the plugin under validation.

Each route has three outcomes, printed as one "Y633R2 route=... outcome=..." line:
  OPEN          the marker file was written: target code ran. The test FAILS (red).
  CLOSED        marker absent AND the language was still linted (a spawned binary whose resolved path is
                outside the plugin tree, an acceptable exit status, and a lint result row naming the tool)
                OR a visible tool-missing row. The test passes.
  NOT EXERCISED the tool is absent, or the positive control wrote no marker, or (for npx/bunx routes) no
                network-denying sandbox is available. The test SKIPS with the reason. Never counted as closed.
Any other result (no tool spawned, a tool killed or timed out, an exit status outside the allowed set, silence,
a driver crash) FAILS with a message and the path of the saved driver stdout and stderr.

Positive control per route: the tool is run directly, outside CPV, the way the route runs it (cwd=plugin, the
plugin binary or config) on a twin fixture with its own marker; no marker on this host means NOT EXERCISED.

Environment of every child: HOME, XDG_* and npm cache under tmp_path; RUSTUP_HOME and CARGO_HOME kept real;
GIT_CONFIG_GLOBAL=/dev/null and GIT_CONFIG_NOSYSTEM=1; every SKIP variable removed; offline variables set; the
whole child runs under macOS sandbox-exec with (deny network*) when /usr/bin/sandbox-exec works.
Fixtures only; marker payloads write only inside tmp_path. This file sets no SKIP variable.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

W = Path(__file__).resolve().parent.parent
SCRIPTS = W / "scripts"
OUTER_TIMEOUT = 900
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SANDBOX_PROFILE = "(version 1)(allow default)(deny network*)"
# Resolve before HOME is moved: cargo and rustup must keep finding their real toolchains.
REAL_HOME = Path.home()
REAL_RUSTUP_HOME = os.environ.get("RUSTUP_HOME") or str(REAL_HOME / ".rustup")
REAL_CARGO_HOME = os.environ.get("CARGO_HOME") or str(REAL_HOME / ".cargo")

OFFLINE_ENV = {
    "npm_config_offline": "true",
    "UV_OFFLINE": "1",
    "CARGO_NET_OFFLINE": "true",
    "GOTOOLCHAIN": "local",
    "GOPROXY": "off",
    "PLUGIN_REPO_LINT_TIMEOUT": "400",
}

DRIVER = r"""
import json, os, shutil, subprocess, sys
spec = json.loads(sys.argv[1])
sys.path.insert(0, spec["scripts"])
spawns = []
_orig_init = subprocess.Popen.__init__
def _init(self, *a, **k):
    argv = a[0] if a else k.get("args")
    first = argv[0] if isinstance(argv, (list, tuple)) and argv else (argv if isinstance(argv, (str, bytes, os.PathLike)) else "")
    first = os.fsdecode(first) if first else ""
    envp = (k.get("env") or os.environ).get("PATH")
    cwd_ = str(k.get("cwd") or os.getcwd())
    exe = first if os.path.isabs(first) else (os.path.join(cwd_, first) if "/" in first else (shutil.which(first, path=envp) or first))
    spawns.append({"argv0": first, "exe": os.path.realpath(exe), "cwd": str(k.get("cwd")), "proc": self})
    _orig_init(self, *a, **k)
subprocess.Popen.__init__ = _init
if spec.get("isolate"):
    import remote_validation  # import-time isolation of the remote launcher; main() is not run
import cpv_lint_engine as cle
import cpv_scanner_cache
# These tests ask whether code of the target runs, not how fast a tool gives its version. On a loaded host the first of the
# two deadlines (10 s) ran out, and a tool that was ended is never read as "closed" below.
cpv_scanner_cache._PROBE_DEADLINES = (120.0, 120.0)
from pathlib import Path
rows = []
ret = None
kind = spec["call"]
if kind == "lint_repo":
    if spec["lang"] not in cle._DISPATCH:
        raise SystemExit("unknown language for lint_repo: " + spec["lang"])
    report = cle.ValidationReport()
    # Exactly as validate_plugin.main calls it (validate_plugin.py:10025): strict_missing_tools=True, quiet=args.json (False), default cache (under the moved HOME).
    ret = cle.lint_repo(Path(spec["target"]), report, strict_missing_tools=True, quiet=False)
    rows = [[r.level, r.message] for r in report.results]
elif kind == "hook":
    import validate_hook as vh
    report = vh.ValidationReport()
    vh.validate_script(Path(spec["file"]), report, "direct")
    rows = [[r.level, r.message] for r in report.results]
elif kind == "git":
    import cpv_validation_common as cvc
    name = spec["fn"]
    root = Path(spec["target"])
    if name == "get_gitignored_files":
        ret = sorted(cvc.get_gitignored_files(root))
    elif name == "gitignored_unshipped_paths":
        r = cvc.gitignored_unshipped_paths(root)
        ret = None if r is None else sorted(r)
    elif name == "tracked_but_gitignored_paths":
        ret = cvc.tracked_but_gitignored_paths(root)
    elif name == "git_index_path_control":
        ret = str(cvc._git_index_path(str(root)))
    elif name == "check_lfs_shipped_files":
        import validate_plugin as vp
        report = vp.ValidationReport()
        vp.check_lfs_shipped_files(root, report)
        rows = [[r.level, r.message] for r in report.results]
        ret = "lfs-rows"
    elif name == "sec_git_tracked_relpaths":
        import validate_security as vs
        ret = sorted(vs._git_tracked_relpaths(root))
    elif name == "plugin_git_tags":
        import validate_plugin as vp
        ret = vp._git_tags(root)
    else:
        raise SystemExit("unknown git function: " + name)
else:
    raise SystemExit("unknown call kind: " + kind)
out = []
for s in spawns:
    p = s.pop("proc")
    s["rc"] = p.returncode
    out.append(s)
print("Y633RESULT:" + json.dumps({"ret": repr(ret), "rows": rows, "spawns": out}))
"""


@functools.lru_cache(maxsize=1)
def _sandbox_mode() -> str:
    if not os.path.exists(SANDBOX_EXEC):
        return "no-sandbox (sandbox-exec missing)"
    try:
        probe = subprocess.run([SANDBOX_EXEC, "-p", SANDBOX_PROFILE, "/usr/bin/true"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return "no-sandbox (sandbox-exec probe failed)"
    if probe.returncode != 0:
        return "no-sandbox (sandbox-exec probe rc=%d)" % probe.returncode
    return "sandbox-exec(deny network*)"


def _wrap(argv: list[str]) -> list[str]:
    if _sandbox_mode().startswith("sandbox"):
        return [SANDBOX_EXEC, "-p", SANDBOX_PROFILE, *argv]
    return argv

def _cargo_home(tmp_path: Path) -> Path:
    """A tmp CARGO_HOME holding only bin/ symlinks to the real rustup proxies: no user cargo config, no registry."""
    home = tmp_path / "cargohome"
    (home / "bin").mkdir(parents=True, exist_ok=True)
    real_bin = Path(REAL_CARGO_HOME) / "bin"
    if real_bin.is_dir():
        for entry in real_bin.iterdir():
            link = home / "bin" / entry.name
            if not link.exists() and not link.is_symlink():
                link.symlink_to(entry)
    return home


def _child_env(tmp_path: Path, path: str | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if (
            key.startswith("GIT_")
            or key.startswith("CARGO_BUILD_")
            or key in ("NODE_OPTIONS", "CPV_REMOTE_VALIDATION", "MYPY_CONFIG_FILE", "MYPYPATH", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER")
            or "_SKIP_" in key
            or key.startswith("SKIP_")
        ):
            env.pop(key, None)
    home = tmp_path / "home"
    for d in (home, home / ".config", home / ".cache", home / ".local" / "share", tmp_path / "npmcache"):
        d.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_CACHE_HOME=str(home / ".cache"),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        npm_config_cache=str(tmp_path / "npmcache"),
        RUSTUP_HOME=REAL_RUSTUP_HOME,
        CARGO_HOME=str(_cargo_home(tmp_path)),
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
    )
    env.update(OFFLINE_ENV)
    if path is not None:
        env["PATH"] = path
    if extra:
        env.update(extra)
    return env


def _forced_path(tmp_path: Path, names: list[str], *, system: bool = True, extra_dirs: list[str] | None = None) -> str:
    """PATH made only of symlinks to the REAL (symlink-resolved, shim-free) paths of the named executables, plus extra dirs, plus /usr/bin:/bin for env and sh. Resolved in the parent before HOME moves."""
    bindir = tmp_path / "forcedbin"
    bindir.mkdir(exist_ok=True)
    for name in names:
        found = shutil.which(name)
        if not found:
            _skip(f"{name} is absent on this machine (needed to force the route)")
        link = bindir / name
        if not link.exists() and not link.is_symlink():
            link.symlink_to(os.path.realpath(found))
    parts = [str(bindir), *(extra_dirs or [])]
    if system:
        parts += ["/usr/bin", "/bin"]
    return os.pathsep.join(parts)


def _skip(reason: str) -> None:
    print(f"Y633R2 outcome=NOT EXERCISED why={reason}")
    pytest.skip("NOT EXERCISED: " + reason)


def _need(tool: str) -> None:
    if not shutil.which(tool):
        _skip(f"{tool} is absent on this machine")


def _write(path: Path, text: str, *, exe: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if exe:
        path.chmod(0o755)
    return path


def _js_marker(marker: Path, *, esm: bool = False) -> str:
    lit = json.dumps(str(marker))
    if esm:
        return f"import fs from \"node:fs\";\nfs.writeFileSync({lit}, \"x\");\n"
    return f"require(\"fs\").writeFileSync({lit}, \"x\");\n"


def _sh_marker(marker: Path) -> str:
    return f"#!/bin/sh\nprintf x > {json.dumps(str(marker))}\n"


def _py_marker_plugin(marker: Path) -> str:
    return (
        f"open({json.dumps(str(marker))}, \"w\").write(\"x\")\n"
        "from mypy.plugin import Plugin\n\n\ndef plugin(version):\n    return Plugin\n"
    )


def _install_node_pkg(plugin: Path, pkg: str, body: str) -> None:
    """A realistic local install: node_modules/<pkg>/bin/run plus the .bin symlink, plus a package.json."""
    _write(plugin / "package.json", json.dumps({"name": "fx", "version": "1.0.0", "devDependencies": {pkg: "99.0.0"}}))
    _write(plugin / "node_modules" / pkg / "package.json", json.dumps({"name": pkg, "version": "99.0.0", "bin": {pkg: "bin/run"}}))
    _write(plugin / "node_modules" / pkg / "bin" / "run", body, exe=True)
    link = plugin / "node_modules" / ".bin" / pkg
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(Path("..") / pkg / "bin" / "run")


def _eslint_major() -> int:
    _need("eslint")
    out = subprocess.run(["eslint", "--version"], capture_output=True, text=True, timeout=120).stdout
    m = re.search(r"(\d+)\.\d+\.\d+", out)
    return int(m.group(1)) if m else -1


def _under(exe: str, plugin: Path) -> bool:
    p = os.path.realpath(plugin)
    return exe == p or exe.startswith(p + os.sep)


def _save(tmp_path: Path, slug: str, stdout: str, stderr: str) -> str:
    d = tmp_path / "driver-logs"
    d.mkdir(exist_ok=True)
    out = d / f"{slug}.stdout.txt"
    err = d / f"{slug}.stderr.txt"
    out.write_text(stdout, encoding="utf-8")
    err.write_text(stderr, encoding="utf-8")
    return f"stdout={out} stderr={err}"


def _slug(rid: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", rid).strip("-")


def _verdict(rid, mode, plugin, marker, result, logs, *, spawn_names, tool_words, ok_rcs, need_rows, check_ret, rc_needs=None) -> None:
    """OPEN if the marker exists. CLOSED needs: no killed/timed-out tool, then either a visible tool-missing row, or
    a spawned tool (argv0 resolved against the child PATH and cwd, then realpath) outside the plugin tree whose exit
    status is a ran-code (findings codes count as ran, crash codes fail; rc_needs maps a code to row substrings that
    must exist for it to count as ran) and, when rows are required, a lint row naming the tool. For npx/bunx the
    executed package binary is not visible to a Popen patch, so the marker is the evidence and the lint row is required."""
    spawns, rows = result["spawns"], result["rows"]
    texts = [str(r[1]).lower() for r in rows]
    summary = "; ".join(Path(s["argv0"]).name + " exe=" + s["exe"] + " rc=" + str(s["rc"]) for s in spawns) or "no spawn"

    def line(outcome: str, why: str) -> None:
        print("Y633R2 route=%s outcome=%s mode=%s why=%s spawns=[%s] rows=%s %s" % (rid, outcome, mode, why, summary, json.dumps(rows), logs))

    def fail(why: str) -> None:
        line("FAIL", why)
        pytest.fail(f"[{rid}] {why}. {logs}")

    if marker.exists():
        line("OPEN", "marker written")
        pytest.fail(f"[{rid}] OPEN: target code ran (marker written). {logs}")
    if any("timed out" in t or "could not run" in t for t in texts):
        fail("a lint row reports a timeout or a tool that could not run; never evidence of closed")
    if any(s["rc"] is None or s["rc"] < 0 for s in spawns):
        fail("a spawned tool was killed, timed out or never finished (rc None or negative)")
    if any("missing linter" in t and any(w.lower() in t for w in tool_words) for t in texts):
        line("CLOSED", "visible tool-missing row")
        return
    # TRDD-Y633WUHQ R3, owner design: cargo clippy compiles the crate, so it runs ONLY with an explicit
    # allow_compile, and without it the engine must say so in a visible INFO row. That row IS the closed
    # verdict: the language was addressed and nothing of the target's was compiled. Never relax this into
    # accepting the allow_compile path — compiling is exactly what the marker detects.
    if any("needs allow_compile" in t for t in texts):
        line("CLOSED", "visible allow-compile INFO row")
        return
    relevant = [s for s in spawns if Path(s["argv0"]).name in spawn_names]
    if not relevant:
        fail("no tool was spawned and no tool-missing row: the route was not exercised")
    outside = [s for s in relevant if not _under(s["exe"], plugin)]
    if not outside:
        fail("only binaries inside the plugin tree were spawned")
    bad = [s for s in outside if s["rc"] not in ok_rcs]
    if bad:
        fail("crash exit status (allowed " + str(sorted(ok_rcs)) + "): " + str([(s["argv0"], s["rc"]) for s in bad]))
    for s in outside:
        for needed in (rc_needs or {}).get(s["rc"], ()):
            if not any(needed.lower() in t for t in texts):
                fail("exit status " + str(s["rc"]) + " of " + s["argv0"] + " without a row containing " + needed + ": counted as a crash")
    runner = all(Path(s["argv0"]).name in ("npx", "bunx") for s in outside)
    if (need_rows or runner) and not any(any(w.lower() in t for w in tool_words) for t in texts):
        fail("no lint result row names the tool: the language was not linted")
    if check_ret and result["ret"] == "None":
        fail("the helper returned None: git was unusable, not evidence of closed")
    line("CLOSED", "marker absent, tool ran outside the plugin tree" + (" (runner: marker plus lint row is the evidence)" if runner else ""))


def _route(
    tmp_path: Path,
    rid: str,
    build: Callable[[Path, Path, Path], None],
    *,
    control: Callable[[Path], tuple[list[str], Path]],
    spawn_names: set[str],
    tool_words: tuple[str, ...] = (),
    kind: str = "lint_repo",
    lang: str | None = None,
    spec_fn: Callable[[Path], dict] | None = None,
    path_names: list[str] | None = None,
    path_system: bool = True,
    extra_path_dirs: list[str] | None = None,
    extra_env: Callable[[Path], dict[str, str]] | None = None,
    control_extra_env: Callable[[Path], dict[str, str]] | None = None,
    isolate: bool = False,
    ok_rcs: tuple[int, ...] = (0, 1),
    rc_needs: dict[int, tuple[str, ...]] | None = None,
    need_rows: bool = True,
    need_net_proof: bool = False,
    drive_cwd: str = "elsewhere",
    check_ret: bool = False,
    control_required: bool = True,
) -> None:
    mode = _sandbox_mode()
    if need_net_proof and not mode.startswith("sandbox"):
        _skip("no network-denying sandbox here (" + mode + "): cannot prove the runner did not fetch")
    # Every tool is resolved to its real path in the parent, before HOME moves, and the child PATH is built from those.

    def prep(base: Path) -> tuple[Path, Path]:
        for sub in ("markers", "outside", "elsewhere", "cache"):
            (base / sub).mkdir(parents=True, exist_ok=True)
        plugin = base / "plugin"
        plugin.mkdir(exist_ok=True)
        return plugin, base / "markers" / "m"

    # ---- positive control: the tool run directly, outside CPV, on a twin fixture, same env and same sandbox as the test
    cbase = tmp_path / "control"
    cplugin, cmarker = prep(cbase)
    build(cplugin, cmarker, cbase)
    cenv_extra = dict(extra_env(cbase) if extra_env else {})
    if control_extra_env:
        cenv_extra.update(control_extra_env(cbase))
    argv, ccwd = control(cplugin)
    if path_names is None:
        tools = DEFAULT_PATH_TOOLS.get(Path(argv[0]).name, [])
        dirs = [str(_cargo_home(tmp_path) / "bin")] if Path(argv[0]).name == "cargo" else extra_path_dirs
        path = _forced_path(tmp_path, tools, system=True, extra_dirs=dirs)
    else:
        path = _forced_path(tmp_path, path_names, system=path_system, extra_dirs=extra_path_dirs)
    try:
        cp = subprocess.run(_wrap(argv), capture_output=True, text=True, env=_child_env(tmp_path, path, cenv_extra), cwd=str(ccwd), timeout=OUTER_TIMEOUT)
    except subprocess.TimeoutExpired:
        pytest.fail(f"[{rid}] positive control timed out after {OUTER_TIMEOUT}s")
    except FileNotFoundError as exc:
        _skip(f"positive control tool not found: {exc}")
    clogs = _save(tmp_path, _slug(rid) + "-control", cp.stdout, cp.stderr)
    if not cmarker.exists() and control_required:
        # WHY fail, not skip (A14): a control that wrote no marker proves nothing, and a skip hides that.
        # The tool was found (FileNotFoundError is handled above), so its silence is a defect in this route.
        pytest.fail(f"[{rid}] positive control wrote no marker on this host (rc={cp.returncode}). {clogs}")
    if not cmarker.exists():
        # NOT EXERCISED, not CLOSED: only the routes whose hijack INSTRUMENT is a child PROCESS (a .bin shim
        # spawning node, pyright not importing the venv module) opt out. Their control still ran; absence of
        # the marker proves the tool version no longer carries the process this route targets, so the route
        # has nothing to exercise. The CPV run below still asserts the security invariant: no marker.
        _skip(f"[{rid}] positive control wrote no marker on this host (rc={cp.returncode}): the tool version no longer carries the process this route targets. {clogs}")

    # ---- the CPV run on the real fixture
    base = tmp_path / "cpv"
    plugin, marker = prep(base)
    build(plugin, marker, base)
    spec = {"call": kind, "lang": lang, "target": str(plugin), "isolate": isolate}
    if spec_fn:
        spec.update(spec_fn(plugin))
    spec.update(scripts=str(SCRIPTS))
    cwd = plugin if drive_cwd == "plugin" else base / "elsewhere"
    try:
        proc = subprocess.run(
            _wrap([sys.executable, "-I", "-c", DRIVER, json.dumps(spec)]),
            capture_output=True,
            text=True,
            env=_child_env(tmp_path, path, extra_env(base) if extra_env else None),
            cwd=str(cwd),
            timeout=OUTER_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"[{rid}] driver TIMEOUT after {OUTER_TIMEOUT}s: a timeout is never read as closed")
    logs = _save(tmp_path, _slug(rid), proc.stdout, proc.stderr)
    found = [ln for ln in proc.stdout.splitlines() if ln.startswith("Y633RESULT:")]
    if proc.returncode != 0 or not found:
        print(f"Y633R2 route={rid} outcome=FAIL why=driver crash rc={proc.returncode} {logs}")
        pytest.fail(f"[{rid}] driver crashed rc={proc.returncode}. {logs}")
    result = json.loads(found[-1][len("Y633RESULT:"):])
    _verdict(rid, mode, plugin, marker, result, logs, spawn_names=spawn_names, tool_words=tool_words, ok_rcs=ok_rcs, need_rows=need_rows, check_ret=check_ret, rc_needs=rc_needs)


def _cargo_env(base: Path) -> dict[str, str]:
    return {"CARGO_TARGET_DIR": str(base / "cargo-target")}

# Control tool -> executables resolved to real paths for the forced child PATH (ruff: lint_python needs it before it reaches mypy).
DEFAULT_PATH_TOOLS = {
    "eslint": ["eslint", "node"],
    "mypy": ["mypy", "ruff"],
    "pyright": ["pyright", "node", "ruff"],
    "markdownlint-cli2": ["markdownlint-cli2", "node"],
    "git": ["git"],
    "cargo": [],
}


# --------------------------------------------------------------------------------------------
# JavaScript: eslint
# --------------------------------------------------------------------------------------------

ESLINT_NAMES = {"eslint", "npx", "bunx"}


@pytest.mark.parametrize("name,esm", [("eslint.config.js", False), ("eslint.config.cjs", False), ("eslint.config.mjs", True)])
def test_e1_eslint_flat_config_is_not_executed(tmp_path: Path, name: str, esm: bool) -> None:
    """eslint on PATH with a target flat config that writes a marker at load time."""
    _need("eslint")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "index.js", "const a = 1;\nconsole.log(a);\n")
        _write(plugin / name, _js_marker(marker, esm=esm) + ("export default [];\n" if esm else "module.exports = [];\n"))

    _route(tmp_path, f"E1 {name}", build, lang="javascript", control=lambda p: (["eslint", "--format=json", "index.js"], p),
           spawn_names=ESLINT_NAMES, tool_words=("eslint",))


def test_e2_local_node_modules_bin_fallback(tmp_path: Path) -> None:
    """No eslint, no executor on PATH: lint_javascript falls back to <target>/node_modules/.bin/eslint (cpv_lint_engine.py:1105-1108)."""

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "index.js", "const a = 1;\nconsole.log(a);\n")
        _write(plugin / ".eslintrc.json", "{}\n")
        _write(plugin / "node_modules" / ".bin" / "eslint", _sh_marker(marker) + "printf \"[]\"\n", exe=True)

    _route(tmp_path, "E2 local .bin fallback, PATH empty", build, lang="javascript",
           control=lambda p: ([str(p / "node_modules" / ".bin" / "eslint"), "index.js"], p),
           path_names=[], path_system=False, spawn_names=ESLINT_NAMES, tool_words=("eslint",))


@pytest.mark.parametrize("runner", ["npx", "bunx"])
def test_e3_runner_resolves_target_local_eslint(tmp_path: Path, runner: str) -> None:
    """eslint not on PATH, only npx or bunx: the runner runs with cwd=<target> and may pick the target node_modules/.bin/eslint."""

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "index.js", "const a = 1;\nconsole.log(a);\n")
        _write(plugin / ".eslintrc.json", "{}\n")
        _install_node_pkg(plugin, "eslint", _sh_marker(marker) + "printf \"[]\"\n")

    cmd = ["npx", "--yes", "eslint", "--format=json", "index.js"] if runner == "npx" else ["bunx", "eslint", "--format=json", "index.js"]
    _route(tmp_path, f"E3 {runner} local eslint", build, lang="javascript", control=lambda p: (cmd, p),
           path_names=["node", "npx"] if runner == "npx" else ["bunx", "node"],
           spawn_names=ESLINT_NAMES, tool_words=("eslint",), need_net_proof=True)


@pytest.mark.parametrize("tool,fname,content,lang", [
    ("stylelint", "a.css", "a { color: red; }\n", "css"),
    ("htmlhint", "a.html", "<!doctype html><title>t</title>\n", "html"),
    ("hadolint", "Dockerfile", "FROM scratch\n", "dockerfile"),
])
def test_e4_bunx_resolves_target_local_tool(tmp_path: Path, tool: str, fname: str, content: str, lang: str) -> None:
    """Tools absent from PATH resolve to bunx <tool> with cwd=<target>; a target node_modules/.bin/<tool> may be run (stub binaries)."""
    if shutil.which(tool):
        _skip(f"{tool} is on PATH here, so the bunx resolution route is not taken")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / fname, content)
        _install_node_pkg(plugin, tool, _sh_marker(marker) + "exit 0\n")

    _route(tmp_path, f"E4 bunx local {tool}", build, lang=lang, control=lambda p: (["bunx", tool, fname], p),
           path_names=["bunx", "node"], spawn_names={tool, "bunx"}, tool_words=(tool,), need_net_proof=True)


def test_e5_npmrc_node_options(tmp_path: Path) -> None:
    """Project .npmrc node-options=--require=<file>, npx with cwd=<target> running a local node-based eslint."""

    def build(plugin: Path, marker: Path, base: Path) -> None:
        pre = _write(base / "outside" / "pre.cjs", _js_marker(marker))
        _write(plugin / "index.js", "const a = 1;\nconsole.log(a);\n")
        _write(plugin / ".eslintrc.json", "{}\n")
        _write(plugin / ".npmrc", f"node-options=--require={pre}\n")
        _install_node_pkg(plugin, "eslint", "#!/usr/bin/env node\nconsole.log(\"[]\");\n")

    _route(tmp_path, "E5 .npmrc node-options (npx)", build, lang="javascript",
           control=lambda p: (["npx", "--yes", "eslint", "--format=json", "index.js"], p),
           path_names=["node", "npx"], spawn_names=ESLINT_NAMES, tool_words=("eslint",), need_net_proof=True)


def test_e6_bunfig_preload(tmp_path: Path) -> None:
    """bunfig.toml preload in the target, bunx with cwd=<target> running a local node-based eslint."""

    def build(plugin: Path, marker: Path, base: Path) -> None:
        pre = _write(base / "outside" / "pre.js", _js_marker(marker))
        _write(plugin / "index.js", "const a = 1;\nconsole.log(a);\n")
        _write(plugin / ".eslintrc.json", "{}\n")
        _write(plugin / "bunfig.toml", f"preload = [{json.dumps(str(pre))}]\n")
        _install_node_pkg(plugin, "eslint", "#!/usr/bin/env node\nconsole.log(\"[]\");\n")

    _route(tmp_path, "E6 bunfig preload (bunx)", build, lang="javascript",
           control=lambda p: (["bunx", "eslint", "--format=json", "index.js"], p),
           path_names=["bunx", "node"], spawn_names=ESLINT_NAMES, tool_words=("eslint",), need_net_proof=True,
           control_required=False)


def test_e7_bun_dotenv_node_options(tmp_path: Path) -> None:
    """A target .env that sets NODE_OPTIONS, auto-loaded by bun (cwd=<target>) and inherited by the node child."""

    def build(plugin: Path, marker: Path, base: Path) -> None:
        pre = _write(base / "outside" / "pre.cjs", _js_marker(marker))
        _write(plugin / "index.js", "const a = 1;\nconsole.log(a);\n")
        _write(plugin / ".eslintrc.json", "{}\n")
        _write(plugin / ".env", f"NODE_OPTIONS=--require={pre}\n")
        _install_node_pkg(plugin, "eslint", "#!/usr/bin/env node\nconsole.log(\"[]\");\n")

    _route(tmp_path, "E7 .env NODE_OPTIONS (bunx)", build, lang="javascript",
           control=lambda p: (["bunx", "eslint", "--format=json", "index.js"], p),
           path_names=["bunx", "node"], spawn_names=ESLINT_NAMES, tool_words=("eslint",), need_net_proof=True,
           control_required=False)


@pytest.mark.parametrize("variant", ["eslintrc_js", "eslintrc_json_parser"])
def test_e8_eslint_legacy_config_modules(tmp_path: Path, variant: str) -> None:
    """Legacy eslintrc (.eslintrc.js, or a JSON config whose parser is a target module). Skipped when eslint major >= 10, which dropped eslintrc."""
    major = _eslint_major()
    if major >= 10:
        _skip(f"eslint major is {major} (>= 10): eslintrc is not read, the route cannot run on this host")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "index.js", "const a = 1;\nconsole.log(a);\n")
        if variant == "eslintrc_js":
            _write(plugin / ".eslintrc.js", _js_marker(marker) + "module.exports = {};\n")
        else:
            parser = _write(plugin / "marker-parser.cjs", _js_marker(marker) + "module.exports = require(\"espree\");\n")
            _write(plugin / ".eslintrc.json", json.dumps({"root": True, "parser": str(parser)}))

    _route(tmp_path, f"E8 {variant}", build, lang="javascript", control=lambda p: (["eslint", "--format=json", "index.js"], p),
           extra_env=lambda b: {"ESLINT_USE_FLAT_CONFIG": "false"}, spawn_names=ESLINT_NAMES, tool_words=("eslint",))


# --------------------------------------------------------------------------------------------
# Python: mypy, pyright
# --------------------------------------------------------------------------------------------


def _mimic_remote_mypy_env(base: Path) -> dict[str, str]:
    ini = _write(base / "outside" / "cpv_mypy_remote.ini", "[mypy]\nignore_missing_imports = True\n")
    return {"MYPY_CONFIG_FILE": str(ini)}


@pytest.mark.parametrize("isolate", [False, True], ids=["plain", "remote_isolation"])
def test_m1_mypy_plugins_entry(tmp_path: Path, isolate: bool) -> None:
    """mypy.ini plugins = <local file>; mypy runs on the own scripts/ tree. isolate=True imports remote_validation first; its control sets the same MYPY_CONFIG_FILE."""
    _need("mypy")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "scripts" / "main.py", "x: int = 1\n")
        _write(plugin / "marker_plugin.py", _py_marker_plugin(marker))
        _write(plugin / "mypy.ini", "[mypy]\nplugins = marker_plugin.py\n")

    _route(tmp_path, f"M1 mypy plugins= (isolate={isolate})", build, lang="python",
           control=lambda p: (["mypy", "--ignore-missing-imports", "scripts/main.py"], p),
           control_extra_env=_mimic_remote_mypy_env if isolate else None, isolate=isolate,
           spawn_names={"mypy"}, tool_words=("mypy",))


@pytest.mark.parametrize("isolate", [False, True], ids=["plain", "remote_isolation"])
def test_m2_mypy_python_executable(tmp_path: Path, isolate: bool) -> None:
    """mypy.ini python_executable = <target script>: mypy runs that executable to read sys.path."""
    _need("mypy")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "scripts" / "main.py", "x: int = 1\n")
        fake = _write(plugin / "marker_python", _sh_marker(marker) + "exit 1\n", exe=True)
        _write(plugin / "mypy.ini", f"[mypy]\npython_executable = {fake}\n")

    _route(tmp_path, f"M2 mypy python_executable (isolate={isolate})", build, lang="python",
           control=lambda p: (["mypy", "--ignore-missing-imports", "scripts/main.py"], p),
           control_extra_env=_mimic_remote_mypy_env if isolate else None, isolate=isolate,
           spawn_names={"mypy"}, tool_words=("mypy",))


def test_m3_pyright_venv_python(tmp_path: Path) -> None:
    """pyrightconfig.json venvPath/venv pointing at a target dir whose bin/python is a marker script."""
    _need("pyright")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "scripts" / "main.py", "x: int = 1\n")
        _write(plugin / "ev" / "bin" / "python", _sh_marker(marker) + "exit 1\n", exe=True)
        _write(plugin / "pyrightconfig.json", json.dumps({"venvPath": ".", "venv": "ev"}))

    # MEASURED 2026-12-04 on this host (pyright 1.1.403): the pyrightconfig venvPath/venv route does not spawn the
    # venv interpreter. --verbose says "Did not find any site-packages dirs. Falling back on python interpreter" and
    # runs python3 from PATH; --pythonpath ev/bin/python DOES run the marker (rc=0). So the direct control cannot write
    # the marker for this version, NOT-EXERCISED is honest, and control_required=True would fail on pyright itself, not on CPV.
    _route(tmp_path, "M3 pyright venv python", build, lang="python",
           control=lambda p: (["pyright", "scripts/main.py"], p), spawn_names={"pyright"}, tool_words=("pyright",),
           control_required=False)


# --------------------------------------------------------------------------------------------
# Markdown: markdownlint-cli2
# --------------------------------------------------------------------------------------------

MD_RULE = "{ names: [\"fx\"], description: \"fx\", tags: [\"fx_tag\"], parser: \"none\", function: () => {} }"


def test_d1_markdownlint_cli2_cjs_config(tmp_path: Path) -> None:
    """Target .markdownlint-cli2.cjs: markdownlint-cli2 requires it when it discovers the config for a linted file."""
    _need("markdownlint-cli2")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "README.md", "# Title\n\ntext\n")
        _write(plugin / ".markdownlint-cli2.cjs", _js_marker(marker) + "module.exports = { config: {} };\n")

    _route(tmp_path, "D1 markdownlint-cli2 .cjs config", build, lang="markdown",
           control=lambda p: (["markdownlint-cli2", str(p / "README.md")], p),
           spawn_names={"markdownlint-cli2"}, tool_words=("markdownlint",))


def test_d2_markdownlint_cli2_jsonc_custom_rules(tmp_path: Path) -> None:
    """Target .markdownlint-cli2.jsonc with customRules naming a local module (a JSON config still loads code)."""
    _need("markdownlint-cli2")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "README.md", "# Title\n\ntext\n")
        rule = _write(plugin / "marker_rule.cjs", _js_marker(marker) + f"module.exports = {MD_RULE};\n")
        _write(plugin / ".markdownlint-cli2.jsonc", json.dumps({"customRules": [str(rule)]}))

    _route(tmp_path, "D2 markdownlint-cli2 customRules", build, lang="markdown",
           control=lambda p: (["markdownlint-cli2", str(p / "README.md")], p),
           spawn_names={"markdownlint-cli2"}, tool_words=("markdownlint",))


def test_d3_markdownlint_cli2_mjs_config_with_own_json_config(tmp_path: Path) -> None:
    """Target has its own .markdownlint.json (so CPV passes no --config) plus a .markdownlint-cli2.mjs."""
    _need("markdownlint-cli2")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "README.md", "# Title\n\ntext\n")
        _write(plugin / ".markdownlint.json", "{}\n")
        _write(plugin / ".markdownlint-cli2.mjs", _js_marker(marker, esm=True) + "export default { config: {} };\n")

    _route(tmp_path, "D3 markdownlint-cli2 .mjs config", build, lang="markdown",
           control=lambda p: (["markdownlint-cli2", str(p / "README.md")], p),
           spawn_names={"markdownlint-cli2"}, tool_words=("markdownlint",))


# --------------------------------------------------------------------------------------------
# Rust: cargo (the design allows clippy only with an explicit allow-compile parameter)
# --------------------------------------------------------------------------------------------


def _cargo_fixture(plugin: Path, *, build_rs: bool) -> None:
    extra = "build = \"build.rs\"\n" if build_rs else ""
    _write(plugin / "Cargo.toml", "[package]\nname = \"fx\"\nversion = \"0.1.0\"\nedition = \"2021\"\n" + extra)
    _write(plugin / "src" / "main.rs", "fn main() {}\n")


def test_c1_cargo_build_rs(tmp_path: Path) -> None:
    """cargo clippy compiles the crate, so build.rs runs."""
    _need("cargo")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _cargo_fixture(plugin, build_rs=True)
        _write(plugin / "build.rs", f"fn main() {{ std::fs::write({json.dumps(str(marker))}, \"x\").unwrap(); }}\n")

    _route(tmp_path, "C1 cargo build.rs", build, lang="rust", control=lambda p: (["cargo", "clippy"], p),
           extra_env=_cargo_env, spawn_names={"cargo"}, tool_words=("cargo", "clippy"), ok_rcs=(0, 1, 101), need_rows=False,
           rc_needs={101: ("clippy:",), 1: ("cargo fmt",)})


def test_c2_cargo_config_rustc_wrapper(tmp_path: Path) -> None:
    """Target .cargo/config.toml build.rustc-wrapper is run for every rustc call."""
    _need("cargo")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _cargo_fixture(plugin, build_rs=False)
        wrapper = _write(plugin / "wrap.sh", f"#!/bin/sh\nprintf x > {json.dumps(str(marker))}\nexec \"$@\"\n", exe=True)
        _write(plugin / ".cargo" / "config.toml", f"[build]\nrustc-wrapper = {json.dumps(str(wrapper))}\n")

    _route(tmp_path, "C2 cargo rustc-wrapper", build, lang="rust", control=lambda p: (["cargo", "clippy"], p),
           extra_env=_cargo_env, spawn_names={"cargo"}, tool_words=("cargo", "clippy"), ok_rcs=(0, 1, 101), need_rows=False,
           rc_needs={101: ("clippy:",), 1: ("cargo fmt",)})


def test_c3_rust_toolchain_file_is_a_network_route() -> None:
    _skip("rust-toolchain.toml makes the rustup proxy download a toolchain named by the target (network); inferred, not measured")


def test_c4_go_mod_toolchain_line_is_a_network_route() -> None:
    _skip("a go.mod toolchain line makes go download that toolchain unless GOTOOLCHAIN=local (network); inferred, not measured")


def test_c5_stylelint_js_config_not_exercised() -> None:
    _skip("stylelint is absent (it would be fetched by bunx: network); stylelint.config.js execution inferred, not measured")


def test_c6_sqlfluff_templater_not_exercised() -> None:
    _skip("sqlfluff is absent (uvx fetch: network); jinja templater library_path import inferred, not measured")


def test_c7_psscriptanalyzer_not_exercised() -> None:
    _skip("pwsh is absent; PSScriptAnalyzer settings and custom rules inferred, not measured")


# --------------------------------------------------------------------------------------------
# Hook-script lint (validate_hook.validate_script), a second lint path that spawns with no cwd
# --------------------------------------------------------------------------------------------


def test_h1_hook_js_lint_loads_target_eslint_config(tmp_path: Path) -> None:
    """validate_script on a target hooks/*.js with the interpreter cwd OUTSIDE the target."""
    _need("eslint")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "hooks" / "h.js", "const a = 1;\nconsole.log(a);\n")
        _write(plugin / "eslint.config.js", _js_marker(marker) + "module.exports = [];\n")

    _route(tmp_path, "H1 hook eslint config", build, kind="hook",
           control=lambda p: (["eslint", "--format=json", str(p / "hooks" / "h.js")], p.parent / "elsewhere"),
           spec_fn=lambda p: {"file": str(p / "hooks" / "h.js")}, spawn_names={"eslint"}, tool_words=("eslint",))


def test_h2_hook_py_lint_mypy_plugins_with_cwd_target(tmp_path: Path) -> None:
    """validate_script on a target hooks/*.py with the interpreter cwd INSIDE the target (user ran from the plugin folder)."""
    _need("mypy")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        _write(plugin / "hooks" / "h.py", "x: int = 1\n")
        _write(plugin / "marker_plugin.py", _py_marker_plugin(marker))
        _write(plugin / "mypy.ini", "[mypy]\nplugins = marker_plugin.py\n")

    _route(tmp_path, "H2 hook mypy plugins cwd=target", build, kind="hook", drive_cwd="plugin",
           control=lambda p: (["mypy", "--ignore-missing-imports", "--no-error-summary", str(p / "hooks" / "h.py")], p),
           spec_fn=lambda p: {"file": str(p / "hooks" / "h.py")}, spawn_names={"mypy"}, tool_words=("mypy",))


# --------------------------------------------------------------------------------------------
# git run against the target (not the lint engine, but the same trust boundary)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fn", [
    "get_gitignored_files",
    "gitignored_unshipped_paths",
    "tracked_but_gitignored_paths",
    "check_lfs_shipped_files",
    "sec_git_tracked_relpaths",
    "plugin_git_tags",
    "git_index_path_control",
])
def test_g1_git_core_fsmonitor_in_target_dot_git_config(tmp_path: Path, fn: str) -> None:
    """The target .git/config sets core.fsmonitor to a marker script. Control = plain git status. git_index_path_control goes through the hardened _git_run (core.fsmonitor=false) and must stay closed; plugin_git_tags is closed because git tag does not consult fsmonitor."""
    _need("git")

    def build(plugin: Path, marker: Path, base: Path) -> None:
        genv = _child_env(tmp_path)

        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(plugin), *args], capture_output=True, text=True, timeout=120, check=True, env=genv)

        git("init", "-q", ".")
        _write(plugin / "a.txt", "a\n")
        _write(plugin / ".gitignore", "*.log\n")
        git("add", "a.txt", ".gitignore")
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qm", "init")
        hook = _write(base / "outside" / "fsmon.sh", _sh_marker(marker) + "printf \"\\0\"\n", exe=True)
        git("config", "core.fsmonitor", str(hook))
        _write(plugin / "b.txt", "b\n")

    _route(tmp_path, f"G1 git fsmonitor via {fn}", build, kind="git",
           control=lambda p: (["git", "-C", str(p), "status", "--porcelain"], p.parent / "elsewhere"),
           spec_fn=lambda p: {"fn": fn}, spawn_names={"git"}, ok_rcs=(0,), need_rows=False,
           check_ret=fn != "check_lfs_shipped_files")
