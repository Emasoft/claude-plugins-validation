"""TRDD-HD4ANIV5 / lane-534: no scanner or helper program is started from the tree CPV inspects.

CPV starts its external programs by bare name. A plugin `bin/` on PATH (Claude Code adds the bin/ of every enabled
plugin to PATH), a relative or empty PATH entry with the cwd inside the target, or the bin/ of another installed
plugin then supplied a planted program that ran. The fix narrows CPV own process PATH
(``cpv_validation_common.harden_process_path``): at import with no roots, and in every entry point with its
target. Each planted file appends to a marker file; a test fails when the marker exists. Every test leaves ONLY
the planted location on PATH, so a pass means the program was refused (the scanner is then reported missing).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import cpv_validation_common as cvc
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="planted programs here are POSIX shell scripts")

# Every program a scan may start by bare name (scanners, launchers, installers, fetchers, notifiers).
PROGRAMS = (
    "semgrep", "trufflehog", "cc-audit", "tirith", "npx", "uvx", "uv", "skill-scanner", "snyk-agent-scan",
    "llm-ext", "fclones", "gh", "curl", "git", "docker", "nix", "brew", "npm", "cargo", "pipx", "pip", "go",
    "osascript", "notify-send", "node", "claude",
)  # fmt: skip


def _plant(path: Path, marker: Path) -> Path:
    """A fake program: elsewhere a shell script that appends its argv to ``marker``; on Windows a copy of
    ``whoami.exe`` (needs nothing but the OS; a planted copy that ran shows as a spawn with no FileNotFoundError,
    as it writes no marker)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import shutil

        path = path.with_suffix(".exe")
        shutil.copyfile(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe", path)
    else:
        path.write_text(f'#!/bin/sh\necho "$0 $*" >> \x27{marker}\x27\nexit 0\n', encoding="utf-8")
        path.chmod(0o755)
    return path


def _plugin(tmp_path: Path, name: str = "plugin") -> Path:
    root = tmp_path / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "t", "version": "1.0.0"}), "utf-8")
    (root / "skills" / "demo").mkdir(parents=True)
    (root / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: demo\n---\nbody\n", "utf-8")
    return root


LAYOUTS = ("target-bin", "relative-entry", "empty-entry", "other-plugin-cache", "other-plugin-dir") + (
    ("linked-plugin-cache",) if os.name != "nt" else ()
)
ENTRY_LAYOUTS = (*LAYOUTS, "bare-target-bin")
# What PATH becomes when no entry is kept: the absolute folders of os.defpath (an empty PATH means the cwd).
_DEFAULT = os.pathsep.join(e for e in os.defpath.split(os.pathsep) if e and os.path.isabs(e)) or os.devnull


def _arrange(layout: str, tmp_path: Path, programs: tuple[str, ...]) -> tuple[Path, Path, Path, str, Path]:
    """Plant ``programs`` for ``layout``. Returns (target root, marker, home, PATH value, cwd)."""
    root = _plugin(tmp_path)
    marker = tmp_path / "marks" / "planted-ran"
    marker.parent.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path
    if layout == "bare-target-bin":
        # A target with no manifest (--bare-folder): only the target root passed by the entry point covers it.
        (root / ".claude-plugin" / "plugin.json").unlink()
        (root / ".claude-plugin").rmdir()
        bin_dir, entry = root / "bin", str(root / "bin")
    elif layout == "target-bin":
        bin_dir, entry = root / "bin", str(root / "bin")
    elif layout in ("relative-entry", "empty-entry"):
        bin_dir, cwd = root, root
        entry = "." if layout == "relative-entry" else os.pathsep
    elif layout == "other-plugin-cache":
        # Another installed plugin, no manifest: caught by the plugin install folder rule.
        bin_dir = home / ".claude" / "plugins" / "cache" / "mkt" / "other" / "1.0.0" / "bin"
        entry = str(bin_dir)
    elif layout == "linked-plugin-cache":
        # A folder outside every plugin whose files link into another installed plugin bin/: the folder is dropped.
        bin_dir = home / ".claude" / "plugins" / "cache" / "mkt" / "linked" / "1.0.0" / "bin"
        link_dir = tmp_path / "linkbin"
        link_dir.mkdir()
        for prog in programs:
            (link_dir / prog).symlink_to(_plant(bin_dir / prog, marker))
        return root, marker, home, str(link_dir), cwd
    else:
        # A --plugin-dir plugin outside HOME: caught by its .claude-plugin marker.
        bin_dir = _plugin(tmp_path, "other-dir-plugin") / "bin"
        entry = str(bin_dir)
    for prog in programs:
        _plant(bin_dir / prog, marker)
    return root, marker, home, entry, cwd


def _use(monkeypatch: pytest.MonkeyPatch, home: Path, entry: str, cwd: Path) -> None:
    monkeypatch.setattr(cvc, "_HARDENED_ROOTS", [], raising=False)  # raising=False: the red run on old code
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("PATH", entry)
    monkeypatch.chdir(cwd)


def _ran(marker: Path) -> str:
    return marker.read_text("utf-8") if marker.exists() else ""


# ── harden_process_path / safe_which (run on every OS) ───────────────────────────────────────────────────────


@pytest.mark.parametrize("layout", LAYOUTS)
def test_hardened_path_cannot_find_a_planted_program(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _marker, home, entry, cwd = _arrange(layout, tmp_path, ("toolx",))
    _use(monkeypatch, home, entry, cwd)
    cvc.harden_process_path([root])
    assert os.environ["PATH"] == _DEFAULT
    assert os.environ["NoDefaultCurrentDirectoryInExePath"] == "1"
    assert cvc.safe_which("toolx") is None


@pytest.mark.parametrize("layout", LAYOUTS)
def test_bare_name_spawn_after_hardening_runs_no_planted_program(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs on every OS (Windows: a copy of whoami.exe is planted). After hardening, a bare-name spawn must not
    start the planted copy: FileNotFoundError, and on POSIX no marker. Also: with nothing kept, PATH must not be
    empty, because execvp reads an empty PATH as the cwd (measured: a planted ./git ran)."""
    root, marker, home, entry, cwd = _arrange(layout, tmp_path, ("toolx",))
    _use(monkeypatch, home, entry, cwd)
    cvc.harden_process_path([root])
    with pytest.raises(FileNotFoundError):
        subprocess.run(["toolx"], capture_output=True, timeout=300, check=False)
    assert _ran(marker) == ""


@POSIX_ONLY
def test_a_root_added_after_the_import_call_drops_a_folder_linking_into_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link resolution is memoised, the verdict is not: the no-root call keeps the folder, the call with the
    target as root drops it."""
    root, marker, home, _entry, cwd = _arrange("target-bin", tmp_path, ("toolx",))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "toolx").symlink_to(root / "bin" / "toolx")
    _use(monkeypatch, home, str(outside), cwd)
    assert cvc.harden_process_path() == str(outside)
    assert cvc.harden_process_path([root]) == _DEFAULT
    with pytest.raises(FileNotFoundError):
        subprocess.run(["toolx"], capture_output=True, timeout=300, check=False)
    assert _ran(marker) == ""


@POSIX_ONLY
@pytest.mark.xfail(
    strict=True,
    reason=(
        "OPEN (lane-534): a kept PATH folder holding a link into a marker-only plugin (a --plugin-dir checkout "
        "outside <config>/plugins) stays on PATH. The marker rule for links was removed because it dropped "
        "/opt/homebrew/bin and ~/.local/bin on a developer machine. safe_which refuses such a copy; a bare-name "
        "spawn with no safe_which gate still starts it."
    ),
)
def test_open_gap_link_into_a_marker_only_plugin_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _plugin(tmp_path)
    dev_plugin = _plugin(tmp_path, "dev-checkout-plugin")
    marker = tmp_path / "marks" / "planted-ran"
    marker.parent.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "toolx").symlink_to(_plant(dev_plugin / "bin" / "toolx", marker))
    _use(monkeypatch, home, str(outside), tmp_path)
    cvc.harden_process_path([root])
    assert cvc.safe_which("toolx") is None  # the gate refuses it
    subprocess.run(["toolx"], capture_output=True, timeout=300, check=False)
    assert _ran(marker) == ""  # fails today: the bare-name spawn ran the dev plugin copy


def test_hardening_keeps_an_outside_folder_and_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _marker, home, entry, cwd = _arrange("target-bin", tmp_path, ("toolx",))
    outside = tmp_path / "tools"
    kept = _plant(outside / "toolx", tmp_path / "unused")
    _use(monkeypatch, home, os.pathsep.join([entry, "", ".", str(outside)]), cwd)
    first = cvc.harden_process_path([root])
    assert first == str(outside)
    assert cvc.harden_process_path() == first  # a later call with no roots keeps the earlier roots
    assert os.path.normcase(cvc.safe_which("toolx") or "") == os.path.normcase(str(kept))


def test_marketplace_bin_above_a_plugin_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin" / "marketplace.json").write_text("{}", "utf-8")
    plugin = market / "plugins" / "p"
    plugin.mkdir(parents=True)
    _plant(market / "bin" / "toolx", tmp_path / "m")
    home = tmp_path / "home"
    home.mkdir()
    _use(monkeypatch, home, str(market / "bin"), tmp_path)
    cvc.harden_process_path([plugin])
    assert os.environ["PATH"] == _DEFAULT


def test_git_only_repository_root_bin_above_the_target_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    target = repo / "sub" / "target"
    target.mkdir(parents=True)
    _plant(repo / "bin" / "toolx", tmp_path / "m")
    home = tmp_path / "home"
    home.mkdir()
    _use(monkeypatch, home, str(repo / "bin"), tmp_path)
    cvc.harden_process_path([target])
    assert os.environ["PATH"] == _DEFAULT


def test_safe_which_refuses_a_program_in_the_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows Python before 3.12 searches the cwd first whatever PATH says: such a result counts as not found."""
    root, _marker, home, _entry, _cwd = _arrange("relative-entry", tmp_path, ("toolx",))
    empty = tmp_path / "empty"
    empty.mkdir()
    _use(monkeypatch, home, str(empty), root)
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(root / name))
    assert cvc.safe_which("toolx") is None


def test_safe_which_goes_on_past_a_copy_in_the_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cwd copy returned first (Windows Python < 3.12) is skipped and the PATH copy, which the OS starts, wins."""
    root, _marker, home, _entry, _cwd = _arrange("relative-entry", tmp_path, ("toolx",))
    outside = tmp_path / "tools"
    kept = _plant(outside / "toolx", tmp_path / "unused")
    _use(monkeypatch, home, str(outside), root)
    import shutil

    real_which = shutil.which

    def windows_like_which(name: str, mode: int = os.F_OK | os.X_OK, path: str | None = None) -> str | None:
        return str(root / name) if path is None else real_which(name, path=path)

    monkeypatch.setattr(shutil, "which", windows_like_which)
    assert os.path.normcase(cvc.safe_which("toolx") or "") == os.path.normcase(str(kept))


@POSIX_ONLY
def test_safe_which_does_not_skip_a_refused_copy_a_bare_spawn_would_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused first hit on PATH (here a plugin install folder, PATH not hardened) is what the OS would start."""
    _root, _marker, home, entry, cwd = _arrange("other-plugin-cache", tmp_path, ("toolx",))
    outside = tmp_path / "tools"
    _plant(outside / "toolx", tmp_path / "unused")
    _use(monkeypatch, home, os.pathsep.join([entry, str(outside)]), cwd)
    assert cvc.safe_which("toolx") is None


@POSIX_ONLY
def test_pre_install_resolver_goes_on_to_a_later_accepted_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``_resolve_executable`` returns the absolute path that runs, so it may take a later accepted copy."""
    import cpv_pre_install_scan as pis

    _root, _marker, home, entry, cwd = _arrange("other-plugin-cache", tmp_path, ("toolx",))
    outside = tmp_path / "tools"
    kept = _plant(outside / "toolx", tmp_path / "unused")
    _use(monkeypatch, home, os.pathsep.join([entry, str(outside)]), cwd)
    assert pis._resolve_executable("toolx") == str(kept)


@pytest.mark.parametrize("layout", LAYOUTS)
def test_marketplace_gh_refused_or_missing_is_a_clear_error(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import validate_security as vs

    root, marker, home, entry, cwd = _arrange(layout, tmp_path, ("gh",))
    _use(monkeypatch, home, entry, cwd)
    # WHY os.defpath is pinned to an empty folder: with every planted entry dropped, hardening falls back to the
    # system folders of os.defpath, and a host gh there (/usr/bin/gh on the GitHub Linux runner) was then found
    # and run, so the outcome depended on the host. The folder sits outside the target and every plugin folder,
    # so hardening keeps it, and it holds no gh: the planted gh refused and no other gh is the controlled case.
    system = tmp_path / "system-bin"
    system.mkdir()
    monkeypatch.setattr(os, "defpath", str(system))
    cvc.harden_process_path([root])
    with pytest.raises(RuntimeError, match="gh CLI not found"):
        vs._resolve_marketplace_plugins("github:example-owner/example-repo")
    assert _ran(marker) == ""


@POSIX_ONLY
def test_folder_with_a_link_into_the_target_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker, home, _entry, cwd = _arrange("target-bin", tmp_path, ("toolx",))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "toolx").symlink_to(root / "bin" / "toolx")
    _use(monkeypatch, home, str(outside), cwd)
    cvc.harden_process_path([root])
    assert os.environ["PATH"] == _DEFAULT
    assert cvc.safe_which("toolx") is None
    assert _ran(marker) == ""


@POSIX_ONLY
def test_folder_with_a_link_to_an_outside_dir_that_points_into_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _marker, home, _entry, cwd = _arrange("target-bin", tmp_path, ("toolx",))
    link_dir = tmp_path / "linkdir"
    link_dir.symlink_to(root / "bin", target_is_directory=True)
    _use(monkeypatch, home, str(link_dir), cwd)
    cvc.harden_process_path([root])
    assert os.environ["PATH"] == _DEFAULT


def test_cpv_own_venv_is_kept_inside_a_plugin_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    prefix = home / ".claude" / "plugins" / "data" / "cpv" / "venv"
    (prefix / "bin").mkdir(parents=True)
    _use(monkeypatch, home, str(prefix / "bin"), tmp_path)
    monkeypatch.setattr(cvc.sys, "prefix", str(prefix))
    monkeypatch.setattr(cvc.sys, "base_prefix", str(tmp_path / "base-python"))
    assert cvc.harden_process_path() == str(prefix / "bin")


def test_a_base_interpreter_prefix_is_not_exempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a venv is CPV own environment: a base prefix inside a plugin folder gets no exemption."""
    home = tmp_path / "home"
    prefix = home / ".claude" / "plugins" / "cache" / "mkt" / "p" / "1.0.0"
    (prefix / "bin").mkdir(parents=True)
    _use(monkeypatch, home, str(prefix / "bin"), tmp_path)
    monkeypatch.setattr(cvc.sys, "prefix", str(prefix))
    monkeypatch.setattr(cvc.sys, "base_prefix", str(prefix))
    assert cvc.harden_process_path() == _DEFAULT


@POSIX_ONLY
@pytest.mark.parametrize("layout", ("target-bin", "bare-target-bin", "other-plugin-cache"))
def test_integrity_file_list_runs_no_planted_git(layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``_plugin_compute_hashes._git_tracked_files`` runs at CPV startup, before an entry point knows its target."""
    import _plugin_compute_hashes as pch

    root, marker, home, entry, cwd = _arrange(layout, tmp_path, ("git",))
    _use(monkeypatch, home, entry, cwd)
    pch._git_tracked_files(root)
    assert _ran(marker) == ""


@pytest.mark.skipif(os.name != "nt", reason="Windows CreateProcess searches the cwd for a bare name")
def test_windows_bare_name_spawn_does_not_search_the_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After hardening, a bare-name spawn must not start a program that sits only in the cwd (Windows)."""
    import shutil

    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    shutil.copy(system32 / "whoami.exe", tmp_path / "cpvprobe534.exe")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(cvc, "_HARDENED_ROOTS", [])
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.chdir(tmp_path)
    cvc.harden_process_path([tmp_path])
    with pytest.raises(FileNotFoundError):
        subprocess.run(["cpvprobe534"], capture_output=True, timeout=300, check=False)
    assert cvc.safe_which("cpvprobe534") is None


# ── real entry points (POSIX: the planted programs are shell scripts) ────────────────────────────────────────


def _run_entry(argv: list[str], home: Path, entry: str, cwd: Path, timeout: int = 600) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("PATH", "CLAUDE_CONFIG_DIR")}
    # GIT_TERMINAL_PROMPT=0: a git the child starts (a clone, a fetch) must fail at once instead of waiting on a
    # credential prompt that no one in a test run can answer.
    env.update({"HOME": str(home), "PATH": entry, "PYTHONDONTWRITEBYTECODE": "1", "GIT_TERMINAL_PROMPT": "0"})
    proc = subprocess.run(
        [sys.executable, *argv], cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    return (proc.stdout or "") + (proc.stderr or "")


@POSIX_ONLY
@pytest.mark.parametrize("layout", ENTRY_LAYOUTS)
def test_validate_security_runs_no_planted_program(layout: str, tmp_path: Path) -> None:
    root, marker, home, entry, cwd = _arrange(layout, tmp_path, PROGRAMS)
    bare = ["--bare-folder"] if layout == "bare-target-bin" else []
    out = _run_entry([str(SCRIPTS / "validate_security.py"), str(root), *bare], home, entry, cwd)
    ran = _ran(marker)
    assert ran == "", ran + out[-3000:]


@POSIX_ONLY
@pytest.mark.parametrize("layout", LAYOUTS)
def test_validate_plugin_runs_no_planted_program(layout: str, tmp_path: Path) -> None:
    root, marker, home, entry, cwd = _arrange(layout, tmp_path, PROGRAMS)
    out = _run_entry([str(SCRIPTS / "validate_plugin.py"), str(root)], home, entry, cwd)
    ran = _ran(marker)
    assert ran == "", ran + out[-3000:]


@POSIX_ONLY
@pytest.mark.parametrize("layout", ENTRY_LAYOUTS)
def test_pre_install_scan_of_a_local_target_runs_no_planted_program(layout: str, tmp_path: Path) -> None:
    root, marker, home, entry, cwd = _arrange(layout, tmp_path, PROGRAMS)
    out = _run_entry([str(SCRIPTS / "cpv_pre_install_scan.py"), str(root), "--json"], home, entry, cwd)
    ran = _ran(marker)
    assert ran == "", ran + out[-3000:]


# Remote targets: the fetch itself (git clone, curl, gh repo clone) must not start a planted program. No network
# is reached either way: with the planted copy refused, nothing named git/curl/gh is left on PATH.
@POSIX_ONLY
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize(
    "argv",
    [
        ("cpv_pre_install_scan.py", "https://github.com/example-owner/example-repo", "--json"),
        ("cpv_pre_install_scan.py", "https://example.invalid/pkg.tar.gz", "--json"),
        ("validate_security.py", "https://github.com/example-owner/example-repo"),
        ("validate_security.py", "--marketplace", "github:example-owner/example-repo"),
    ],
    ids=["preinstall-git", "preinstall-curl", "security-gh", "security-marketplace-gh"],
)
def test_remote_fetch_runs_no_planted_program(layout: str, argv: tuple[str, ...], tmp_path: Path) -> None:
    _root, marker, home, entry, cwd = _arrange(layout, tmp_path, PROGRAMS)
    out = _run_entry([str(SCRIPTS / argv[0]), *argv[1:]], home, entry, cwd, timeout=300)
    ran = _ran(marker)
    assert ran == "", ran + out[-3000:]


# cpv_marketplace_input is imported by cpv_batch_orchestrator and cpv_scope_doctor_input, which do not load
# cpv_validation_common: its clone must narrow PATH itself.
@POSIX_ONLY
@pytest.mark.parametrize("layout", LAYOUTS)
def test_marketplace_input_clone_runs_no_planted_git(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cpv_marketplace_input as cmi

    _root, marker, home, entry, cwd = _arrange(layout, tmp_path, ("git",))
    _use(monkeypatch, home, entry, cwd)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")  # after the fix a real git may try the (missing) repo
    dest = tmp_path / "clones"
    dest.mkdir()
    with pytest.raises(cmi.InputResolutionError):
        cmi._shallow_clone("example-owner", "example-repo", dest)
    assert _ran(marker) == ""
