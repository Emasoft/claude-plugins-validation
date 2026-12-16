"""Issue #352 — defects in the generated scripts/publish.py (items 4, 3, 1).

Item 4 (G0 push detection): _push_in_flight matched the words git and push
anywhere in an ancestor command line, so a wrapper shell that only mentioned
them counted as a push. These tests pin the token parser from both sides.

The tests import the RENDERED canon (the bytes plugins actually receive), the
same way tests/test_issue_192_gate_standalone.py does.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, gen_publish_py  # noqa: E402


def _render() -> str:
    p = PluginParams(
        name="probe-plugin",
        description="probe",
        author="probe",
        author_email="probe@example.com",
        license="MIT",
        python_version="3.12",
        github_owner="probe-owner",
        marketplace="probe-marketplace",
    )
    return gen_publish_py(p)


@pytest.fixture(scope="module")
def emitted(tmp_path_factory):
    """The rendered canon, imported as a module from a scratch dir."""
    root = tmp_path_factory.mktemp("emitted-publish-352")
    path = root / "publish.py"
    path.write_text(_render(), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("emitted_publish_352", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── Item 4: G0 push detection parses each ancestor command line ──────────────


@pytest.mark.parametrize(
    "cmdline",
    [
        "git push origin main",
        "git -C /x push",
        "git -c a=b push",
        "git --no-pager push",
        "/repo/.git/hooks/pre-push origin url",
        "sh git-hooks/pre-push origin url",
    ],
)
def test_item4_push_command_lines_are_a_push(emitted, cmdline):
    assert emitted._push_in_flight([(1, cmdline)]) is True


@pytest.mark.parametrize(
    "cmdline",
    [
        "sh -c 'git status; cat hooks/pre-push'",
        "git status",
        "git log --grep=push",
        "python publish.py --gate",
    ],
)
def test_item4_non_push_command_lines_are_not_a_push(emitted, cmdline):
    assert emitted._push_in_flight([(1, cmdline)]) is False


def test_item4_unbalanced_quote_with_git_and_push_fails_closed(emitted):
    """A line shlex cannot parse falls back to the substring test: git and push present means True."""
    assert emitted._push_in_flight([(1, 'sh -c "git push origin')]) is True


def test_item4_empty_ancestry_is_none(emitted):
    assert emitted._push_in_flight([]) is None


@pytest.mark.parametrize(
    "cmdline",
    [
        "git.exe push origin main",
        r"C:\Git\cmd\git.exe push origin main",
    ],
)
def test_item4_windows_push_lines_are_a_push(emitted, cmdline):
    assert emitted._push_in_flight([(1, cmdline)]) is True


@pytest.mark.parametrize("cmdline", [r"C:\Git\cmd\git.exe status", "git.exe status origin"])
def test_item4_windows_non_push_lines_are_not_a_push(emitted, cmdline):
    assert emitted._push_in_flight([(1, cmdline)]) is False


@pytest.mark.parametrize(
    "cmdline",
    [
        "cat git-hooks/pre-push",
        "git diff -- git-hooks/pre-push",
        "/usr/bin/git diff -- git-hooks/pre-push",
    ],
)
def test_item4_mentions_of_the_hook_path_in_other_commands_are_not_a_push(emitted, cmdline):
    assert emitted._push_in_flight([(1, cmdline)]) is False


@pytest.mark.parametrize("cmdline", ["/bin/cat /repo/git-hooks/pre-push", "/usr/bin/less /repo/git-hooks/pre-push"])
def test_item4_absolute_path_wrapper_around_the_hook_path_is_not_a_push(emitted, cmdline):
    assert emitted._push_in_flight([(1, cmdline)]) is False


@pytest.mark.parametrize(
    "cmdline",
    [
        "/Users/me/My Drive/proj/.git/hooks/pre-push origin url",
        "sh /Users/me/My Drive/proj/.git/hooks/pre-push origin url",
    ],
)
def test_item4_spaced_git_hooks_path_is_a_push(emitted, cmdline):
    # ps prints argv unquoted, so a spaced path splits into words; the standard hook location is
    # matched as text, which fails closed.
    assert emitted._push_in_flight([(1, cmdline)]) is True


# ── Item 3: a git-cliff failure names its fallback instead of silently picking patch ──


def _stub_bump_subprocess(monkeypatch, emitted, *, cliff_rc, cliff_stdout="", cliff_stderr="", tag_stdout=""):
    """Stub git-cliff and `git tag -l`; any other subprocess call fails the test."""
    monkeypatch.setattr(emitted.shutil, "which", lambda _name: "/usr/bin/git-cliff")
    monkeypatch.setattr(emitted, "_exe", lambda name: name)

    def fake_run(argv, **_kw):
        if "--bumped-version" in argv:
            return subprocess.CompletedProcess(argv, cliff_rc, stdout=cliff_stdout, stderr=cliff_stderr)
        assert argv == ["git", "tag", "-l"], argv
        return subprocess.CompletedProcess(argv, 0, stdout=tag_stdout, stderr="")

    monkeypatch.setattr(emitted.subprocess, "run", fake_run)


def test_item3_git_cliff_failure_prints_reason_and_falls_back_to_patch(emitted, monkeypatch, tmp_path, capsys):
    _stub_bump_subprocess(monkeypatch, emitted, cliff_rc=2, cliff_stderr="fatal: no tags found\nsecond line\n")
    assert emitted.detect_bump_type(tmp_path, "1.0.0") == "patch"
    out = capsys.readouterr().out
    assert "git-cliff --bumped-version exited 2" in out
    assert "fatal: no tags found" in out
    assert "second line" not in out
    assert "no tags exist yet" in out


def test_item3_git_cliff_failure_with_tags_does_not_claim_no_tags(emitted, monkeypatch, tmp_path, capsys):
    _stub_bump_subprocess(monkeypatch, emitted, cliff_rc=2, cliff_stderr="error: parse failed", tag_stdout="v1.0.0\n")
    assert emitted.detect_bump_type(tmp_path, "1.0.0") == "patch"
    out = capsys.readouterr().out
    assert "error: parse failed" in out
    assert "no tags exist yet" not in out


def test_item3_successful_bump_is_unchanged_and_silent(emitted, monkeypatch, tmp_path, capsys):
    _stub_bump_subprocess(monkeypatch, emitted, cliff_rc=0, cliff_stdout="v1.3.0\n")
    assert emitted.detect_bump_type(tmp_path, "1.2.3") == "minor"
    assert "exited" not in capsys.readouterr().out


# ── Item 1: install_hook refuses to re-point an existing core.hooksPath ──────


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True).stdout.strip()


def _hook_repo(tmp_path: Path, monkeypatch) -> Path:
    """A temporary repo with git-hooks/pre-push; global and system git config are hidden."""
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "git-hooks").mkdir()
    (repo / "git-hooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
    return repo


def _set_previous_hooks_path(repo: Path) -> None:
    (repo / "custom-hooks").mkdir()
    (repo / "custom-hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
    (repo / "custom-hooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
    _git(repo, "config", "--local", "core.hooksPath", "custom-hooks")


def test_item1_no_previous_value_installs_as_before(emitted, monkeypatch, tmp_path):
    repo = _hook_repo(tmp_path, monkeypatch)
    assert emitted.install_hook(repo) == 0
    assert _git(repo, "config", "--get", "core.hooksPath") == "git-hooks"
    assert (repo / ".git" / "hooks" / "pre-push").is_file()


def test_item1_previous_hooks_path_is_refused_and_lists_hooks(emitted, monkeypatch, tmp_path, capsys):
    repo = _hook_repo(tmp_path, monkeypatch)
    _set_previous_hooks_path(repo)
    assert emitted.install_hook(repo) == 1
    out = capsys.readouterr().out
    assert "custom-hooks" in out
    assert "pre-commit, pre-push" in out
    assert "not changed" in out
    assert _git(repo, "config", "--get", "core.hooksPath") == "custom-hooks"


def test_item1_override_flag_installs_and_warns(emitted, monkeypatch, tmp_path, capsys):
    repo = _hook_repo(tmp_path, monkeypatch)
    _set_previous_hooks_path(repo)
    assert emitted.install_hook(repo, allow_override=True) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out
    assert "pre-commit, pre-push" in out
    assert _git(repo, "config", "--get", "core.hooksPath") == "git-hooks"


def test_item1_tilde_hooks_path_lists_hooks_of_the_expanded_dir(emitted, monkeypatch, tmp_path, capsys):
    repo = _hook_repo(tmp_path, monkeypatch)
    home = tmp_path / "home"
    (home / "x").mkdir(parents=True)
    (home / "x" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("HOME", str(home))
    _git(repo, "config", "--local", "core.hooksPath", "~/x")
    assert emitted.install_hook(repo) == 1
    assert "pre-commit" in capsys.readouterr().out
    assert _git(repo, "config", "--get", "core.hooksPath") == "~/x"


# ── Item 2: a first publish cannot list the plugin before the push creates its commits ──


class _Run:
    def __init__(self, rc: int, out: str = "", err: str = "") -> None:
        self.returncode, self.stdout, self.stderr = rc, out, err


def _stub_gh_api(monkeypatch, emitted, result: _Run) -> None:
    monkeypatch.setattr(emitted.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(emitted, "_refuse_cwd_hit", lambda name, path: path)
    monkeypatch.setattr(emitted.subprocess, "run", lambda *a, **k: result)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_Run(0, "[{}]"), False),
        (_Run(1, "", "gh: Git Repository is empty. (HTTP 409)"), True),
        (_Run(1, "", "gh: Not Found (HTTP 404)"), True),
        (_Run(1, "", "error connecting to api.github.com"), False),
        (_Run(1, "", "gh: Bad credentials (HTTP 401)"), False),
    ],
)
def test_item2_only_an_empty_or_missing_repository_counts_as_a_first_publish(monkeypatch, emitted, result, expected):
    _stub_gh_api(monkeypatch, emitted, result)
    assert emitted._plugin_repo_has_no_commits("o/r") is expected


def test_item2_no_gh_cli_is_not_a_first_publish(monkeypatch, emitted):
    monkeypatch.setattr(emitted.shutil, "which", lambda name: None)
    monkeypatch.setattr(emitted, "_refuse_cwd_hit", lambda name, path: path)
    assert emitted._plugin_repo_has_no_commits("o/r") is False


def _wire_layout_a(monkeypatch, emitted, tmp_path, *, listed: bool, empty: bool) -> None:
    wf = tmp_path / "notify-marketplace.yml"
    wf.write_text("name: notify\n", encoding="utf-8")
    details = {"notify_workflow": str(wf), "mkt_owner": "mo", "mkt_repo": "mr"}
    monkeypatch.setattr(emitted, "_detect_layout", lambda root: ("A", details))
    monkeypatch.setattr(emitted.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(emitted, "_gh_secret_exists", lambda root, name: True)
    monkeypatch.setattr(emitted, "_current_repo_slug", lambda root: "po/pr")
    monkeypatch.setattr(emitted, "_read_plugin_name", lambda root: "pname")
    monkeypatch.setattr(emitted, "_fetch_remote_marketplace_json", lambda o, r: {"plugins": []})
    monkeypatch.setattr(emitted, "_plugin_in_remote_marketplace", lambda j, n, s: listed)
    monkeypatch.setattr(emitted, "_plugin_repo_has_no_commits", lambda slug: empty)
    monkeypatch.setattr(emitted, "_remote_has_receiver_workflow", lambda o, r: True)
    emitted._DEFERRED_LISTING.clear()


def test_item2_a_first_publish_defers_the_listing_and_records_the_entry(monkeypatch, emitted, tmp_path):
    _wire_layout_a(monkeypatch, emitted, tmp_path, listed=False, empty=True)
    emitted.stage_marketplace_registration(tmp_path)
    assert emitted._DEFERRED_LISTING["name"] == "pname"
    assert '"repo": "po/pr"' in emitted._DEFERRED_LISTING["entry"]
    emitted._DEFERRED_LISTING.clear()


def test_item2_an_unlisted_plugin_whose_repo_has_commits_stays_blocked(monkeypatch, emitted, tmp_path):
    _wire_layout_a(monkeypatch, emitted, tmp_path, listed=False, empty=False)
    with pytest.raises(SystemExit) as exc:
        emitted.stage_marketplace_registration(tmp_path)
    assert exc.value.code == 1
    assert not emitted._DEFERRED_LISTING


def test_item2_a_listed_plugin_defers_nothing(monkeypatch, emitted, tmp_path):
    _wire_layout_a(monkeypatch, emitted, tmp_path, listed=True, empty=True)
    emitted.stage_marketplace_registration(tmp_path)
    assert not emitted._DEFERRED_LISTING


def test_item2_after_the_release_a_missing_listing_fails_the_run(monkeypatch, emitted, tmp_path):
    _wire_layout_a(monkeypatch, emitted, tmp_path, listed=False, empty=True)
    emitted.stage_marketplace_registration(tmp_path)
    with pytest.raises(SystemExit) as exc:
        emitted._verify_deferred_listing(tmp_path, dry_run=False)
    assert exc.value.code == 1
    emitted._DEFERRED_LISTING.clear()


def test_item2_after_the_release_a_present_listing_passes(monkeypatch, emitted, tmp_path):
    _wire_layout_a(monkeypatch, emitted, tmp_path, listed=False, empty=True)
    emitted.stage_marketplace_registration(tmp_path)
    monkeypatch.setattr(emitted, "_plugin_in_remote_marketplace", lambda j, n, s: True)
    emitted._verify_deferred_listing(tmp_path, dry_run=False)
    emitted._DEFERRED_LISTING.clear()


def test_item2_the_post_release_check_is_a_no_op_when_nothing_was_deferred(emitted, tmp_path):
    emitted._DEFERRED_LISTING.clear()
    emitted._verify_deferred_listing(tmp_path, dry_run=False)
