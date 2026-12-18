"""TRDD-XK00V1IY: a FEATURE-branch push is validated, not only secret-scanned.

Owner rule: nothing invalid or unsafe may reach GitHub by any route. A feature-only push used to be
allowed after the trufflehog scan alone; now both pre-push hooks (CPV's own git-hooks/pre-push and the
generated POSIX-sh canon) also run ``scripts/publish.py --validate-commit <sha>`` for every distinct
pushed commit, and any non-zero verdict blocks. Each "allowed" case has a "blocked" twin through the
same code path, differing only in the validator's verdict, so every assertion can fail.

Hermetic: the fixture repos and stub PATH of test_issue_169 (stub trufflehog, real git/python3, no
uv), plus a stub scripts/publish.py that records each ``--validate-commit`` sha in VALIDATE_CALLED.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from test_issue_169_prepush_branch_aware import (  # noqa: E402
    SH,
    _add_feature_commit,
    _init_repo,
    _run_cpv,
    _run_generated,
    _stdin,
    _stub_bin,
    _write_generated_hook,
)

REPO_ROOT = TESTS.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import (  # noqa: E402
    PluginParams,
    gen_pre_push_hook,
    gen_publish_py,
)

_PARAMS = PluginParams(
    name="demo-plugin",
    description="demo",
    author="Emasoft",
    author_email="demo@example.com",
    github_owner="Emasoft",
)


def _validated(repo: Path) -> list[str]:
    log = repo / "VALIDATE_CALLED"
    return log.read_text().splitlines() if log.exists() else []


def _run(kind: str, repo: Path, binp: Path, stdin: str) -> subprocess.CompletedProcess[str]:
    if kind == "generated":
        _write_generated_hook(repo)
        return _run_generated(repo, binp, stdin)
    return _run_cpv(repo, binp, stdin)


# ── (a) + (b): a feature-only push needs a passing validation as well as a clean scan ──


@pytest.mark.parametrize("kind", ["cpv", "generated"])
def test_feature_push_with_failing_validation_is_blocked_after_a_clean_scan(tmp_path: Path, kind: str) -> None:
    repo, _base = _init_repo(tmp_path)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    (repo / "VALIDATE_EXIT").write_text("3")
    r = _run(kind, repo, binp, _stdin("refs/heads/feat", tip))
    assert r.returncode != 0, r.stdout + r.stderr
    assert _validated(repo) == [tip], "the pushed commit itself must be the one validated"
    assert "failed strict validation" in r.stdout + r.stderr
    assert not (repo / "GATE_CALLED").exists(), "a feature push never takes the release gate"


@pytest.mark.parametrize("kind", ["cpv", "generated"])
def test_feature_push_with_passing_validation_is_allowed(tmp_path: Path, kind: str) -> None:
    repo, _base = _init_repo(tmp_path)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    r = _run(kind, repo, binp, _stdin("refs/heads/feat", tip))
    assert r.returncode == 0, r.stdout + r.stderr
    assert _validated(repo) == [tip]


@pytest.mark.parametrize("kind", ["cpv", "generated"])
def test_a_failed_scan_blocks_before_any_validation(tmp_path: Path, kind: str) -> None:
    repo, _base = _init_repo(tmp_path)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    binp = _stub_bin(tmp_path, trufflehog_exit=183)
    r = _run(kind, repo, binp, _stdin("refs/heads/feat", tip))
    assert r.returncode != 0
    assert _validated(repo) == [], "validation runs only after a passing secret scan"


@pytest.mark.parametrize("kind", ["cpv", "generated"])
def test_two_refs_at_one_commit_validate_that_commit_once(tmp_path: Path, kind: str) -> None:
    repo, _base = _init_repo(tmp_path)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    subprocess.run(["git", "-C", str(repo), "branch", "feat2", tip], check=True, capture_output=True)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    stdin = _stdin("refs/heads/feat", tip) + _stdin("refs/heads/feat2", tip)
    r = _run(kind, repo, binp, stdin)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _validated(repo) == [tip]


def test_cpv_hook_strips_git_dir_from_the_validator(tmp_path: Path) -> None:
    """Git exports GIT_DIR to a hook run from a linked worktree; the validator must not inherit it."""
    repo, _base = _init_repo(tmp_path)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    (repo / "scripts" / "publish.py").write_text(
        "import os, pathlib, sys\n"
        "pathlib.Path('VALIDATE_ENV').write_text(repr(os.environ.get('GIT_DIR')))\n"
        "sys.exit(0)\n"
    )
    from test_issue_169_prepush_branch_aware import (  # noqa: PLC0415
        CPV_HOOK,
        _env,
        _push_url,
    )

    env = _env(binp)
    env["GIT_DIR"] = str(repo / ".git")
    r = subprocess.run(
        [sys.executable, str(CPV_HOOK), "origin", _push_url(repo)],
        cwd=str(repo),
        input=_stdin("refs/heads/feat", tip),
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (repo / "VALIDATE_ENV").read_text() == "None"


# ── (c): the release path is unchanged ──


def test_release_push_on_the_cpv_hook_still_takes_the_release_gate(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    r = _run_cpv(repo, binp, _stdin("refs/heads/master", head))
    assert r.returncode != 0
    assert "Direct push not allowed" in r.stdout + r.stderr
    assert _validated(repo) == [], "a release push is judged by the release gate, not --validate-commit"


def test_release_push_on_the_generated_hook_still_runs_the_gate(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    _write_generated_hook(repo, gate_exit=0)
    r = _run_generated(repo, binp, _stdin("refs/heads/master", head))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (repo / "GATE_CALLED").read_text() == "--gate"
    assert _validated(repo) == []


# ── (d): the generated hook text ──


def test_generated_hook_validates_after_the_scan_and_before_the_final_exit() -> None:
    text = gen_pre_push_hook(_PARAMS)
    scan = text.index('secret_scan_range "$localsha" "$remotesha" "$short" || scan_failed=1')
    gate = text.index("\trun_release_gate\n\texit $?\nfi\n")
    validate = text.index('if ! run_validate_commit "$pushed_commit"; then')
    final = text.rindex("\nexit 0\n")
    assert scan < gate < validate < final
    assert text.endswith("exit 0\n")
    assert 'publish.py --validate-commit "$1" </dev/null' in text
    assert "unset GIT_DIR " in text


def test_generated_hook_is_valid_posix_sh(tmp_path: Path) -> None:
    hook = tmp_path / "hook.sh"
    hook.write_text(gen_pre_push_hook(_PARAMS))
    r = subprocess.run([SH, "-n", str(hook)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


# ── (e): --validate-commit accepts only a full lowercase hex id ──

_BAD_IDS = ["HEAD", "main", "-x", "abc123", "A" * 40, "g" * 40, "a" * 41, "*", "a" * 39 + "?", "a" * 38 + "[a]"]


@pytest.mark.parametrize("bad", _BAD_IDS)
def test_cpv_publish_rejects_a_non_hex_commit_id(bad: str) -> None:
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "publish.py"), f"--validate-commit={bad}"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 2, r.stdout + r.stderr
    assert "full lowercase hex commit id" in r.stderr


@pytest.mark.parametrize("bad", _BAD_IDS)
def test_generated_publish_rejects_a_non_hex_commit_id(tmp_path: Path, bad: str) -> None:
    publish = tmp_path / "publish.py"
    publish.write_text(gen_publish_py(_PARAMS))
    r = subprocess.run(
        [sys.executable, str(publish), f"--validate-commit={bad}"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 2, r.stdout + r.stderr
    assert "full lowercase hex commit id" in r.stdout + r.stderr


def test_cpv_publish_validates_the_named_commit_not_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``stage_validate_committed_candidate(root, sha)`` checks out ``sha``, not HEAD."""
    import publish as cpv_publish  # noqa: PLC0415

    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    root = tmp_path / "plug"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "marker.txt").write_text("first\n", encoding="utf-8")
    subprocess.run([*git, "-C", str(root), "add", "marker.txt"], check=True)
    subprocess.run([*git, "-C", str(root), "commit", "-q", "-m", "one"], check=True)
    first = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    (root / "marker.txt").write_text("second\n", encoding="utf-8")
    subprocess.run([*git, "-C", str(root), "commit", "-q", "-am", "two"], check=True)
    seen: list[str] = []

    def fake_run(cmd, cwd, *, check=True, env=None, timeout=0):  # noqa: ANN001
        seen.append((Path(cwd) / "marker.txt").read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(cpv_publish, "run", fake_run)
    assert cpv_publish.stage_validate_committed_candidate(root, first) == 0
    assert seen == ["first\n"]


# ── review follow-ups: the bypass guard, a validator that cannot start, the real chain ──


def test_cpv_publish_validate_commit_refuses_a_skip_variable() -> None:
    env = dict(os.environ)
    env["SKIP_ANYTHING"] = "1"
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "publish.py"), "--validate-commit", "a" * 40],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 1, r.stdout + r.stderr
    assert "SKIP_ANYTHING" in r.stdout + r.stderr


def test_generated_publish_validate_commit_refuses_a_skip_variable(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    (repo / "scripts" / "publish.py").write_text(gen_publish_py(_PARAMS))
    env = dict(os.environ)
    env["SKIP_ANYTHING"] = "1"
    r = subprocess.run(
        [sys.executable, str(repo / "scripts" / "publish.py"), "--validate-commit", head],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 1, r.stdout + r.stderr
    assert "SKIP_ANYTHING" in r.stdout + r.stderr
    assert not (repo / "VALIDATE_CALLED").exists()


def _worktree_count(root: Path) -> int:
    out = subprocess.run(
        ["git", "-C", str(root), "worktree", "list"], capture_output=True, text=True, check=True
    ).stdout
    return len(out.strip().splitlines())


def test_a_validator_that_cannot_start_blocks_and_leaves_no_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import publish as cpv_publish  # noqa: PLC0415

    repo, head = _init_repo(tmp_path)

    def no_uv(*_a, **_k):  # noqa: ANN002, ANN003
        raise FileNotFoundError(2, "No such file or directory", "uv")

    monkeypatch.setattr(cpv_publish, "run", no_uv)
    assert cpv_publish.stage_validate_committed_candidate(repo, head) == 1
    assert _worktree_count(repo) == 1, "the scratch checkout must be removed on this path too"


def _run_cpv_hook_without_skip_vars(repo: Path, binp: Path, stdin: str) -> subprocess.CompletedProcess[str]:
    """Run the CPV hook with the stub PATH and no skip variables in the environment.

    The test runner may export skip variables (e.g. PLUGIN_SKIP_GITHUB_INTEGRITY); Gate 0 of the
    real publisher would refuse them first, so they are removed to reach the validator step.
    """
    from test_issue_169_prepush_branch_aware import (  # noqa: PLC0415
        CPV_HOOK,
        _env,
        _push_url,
    )

    env = {k: v for k, v in _env(binp).items() if not k.startswith(("PLUGIN_SKIP_", "CPV_SKIP_", "SKIP_"))}
    return subprocess.run(
        [sys.executable, str(CPV_HOOK), "origin", _push_url(repo)],
        cwd=str(repo),
        input=stdin,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )


def test_real_hook_to_real_publisher_blocks_a_failing_validator(tmp_path: Path) -> None:
    """The CPV hook runs the REAL publish.py main() through `uv run python` (only the plugin root is
    pointed at the fixture repo). The real scratch checkout is made, the strict validator fails
    (the fixture has no validator script), the push is blocked, and no checkout is left behind."""
    repo, _base = _init_repo(tmp_path)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    (repo / "scripts" / "publish.py").write_text(
        "import pathlib, sys\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "import publish\n"
        "publish.get_plugin_root = lambda: pathlib.Path(__file__).resolve().parent.parent\n"
        "sys.exit(publish.main())\n"
    )
    r = _run_cpv_hook_without_skip_vars(repo, binp, _stdin("refs/heads/feat", tip))
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "Gate 11b" in out, out
    assert "failed strict validation" in out, out
    assert _worktree_count(repo) == 1


def test_cpv_hook_without_uv_blocks_before_running_the_publisher(tmp_path: Path) -> None:
    """Step 3: the CPV hook validates with `uv run python` only; with no uv on PATH it blocks and
    never falls back to another interpreter."""
    repo, _base = _init_repo(tmp_path)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    (binp / "uv").unlink()
    r = _run_cpv_hook_without_skip_vars(repo, binp, _stdin("refs/heads/feat", tip))
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "uv is not installed" in out, out
    assert _validated(repo) == [], "no interpreter fallback may run the publisher"


def test_generated_readme_with_an_owner_and_no_marketplace_has_no_empty_link_text() -> None:
    """An empty --marketplace (the CLI default) rendered "[ marketplace](...)" (MD039 NIT), which the
    strict feature-push validation then blocked on the plugin's first push."""
    from generate_plugin_repo import gen_readme  # noqa: PLC0415

    assert "[ marketplace]" not in gen_readme(_PARAMS)
    with_mp = PluginParams(
        name="demo-plugin",
        description="demo",
        author="Emasoft",
        author_email="demo@example.com",
        github_owner="Emasoft",
        marketplace="demo-mp",
    )
    assert "[demo-mp marketplace](https://github.com/Emasoft/demo-mp)" in gen_readme(with_mp)


@pytest.mark.parametrize("owner", ["Emasoft", ""])
@pytest.mark.parametrize("marketplace", ["", "demo-mp"])
def test_generated_readme_never_has_two_blank_lines_in_a_row(owner: str, marketplace: str) -> None:
    """markdownlint MD012: dropping the empty Marketplace section must not leave a double blank line.

    The 5.39.0 guard removed the empty "[ marketplace]" link but left the template's own blank lines
    around the empty section, so a plugin generated without --marketplace still failed strict
    validation with two MD012 NITs at the section's place.
    """
    from generate_plugin_repo import gen_readme  # noqa: PLC0415

    params = PluginParams(
        name="demo-plugin",
        description="demo",
        author="Emasoft",
        author_email="demo@example.com",
        github_owner=owner,
        marketplace=marketplace,
    )
    readme = gen_readme(params)
    assert "\n\n\n" not in readme
    assert "## License" in readme
    assert ("## Marketplace" in readme) == bool(marketplace)


def test_generated_readme_code_fences_all_have_a_language() -> None:
    """markdownlint MD040: the Project Structure fence of a generated README had no language tag.

    Strict validation of a scaffold reported "Code block at line 113 missing language tag" for that
    fence. Every opening fence must now carry a language (text for the tree).
    """
    from generate_plugin_repo import gen_readme  # noqa: PLC0415

    params = PluginParams(
        name="demo-plugin",
        description="demo",
        author="Emasoft",
        author_email="demo@example.com",
        github_owner="Emasoft",
        marketplace="demo-mp",
    )
    inside = False
    untagged = []
    for number, line in enumerate(gen_readme(params).splitlines(), start=1):
        if line.startswith("```"):
            if not inside and line.strip() == "```":
                untagged.append(number)
            inside = not inside
    assert untagged == [], f"opening code fences without a language at README lines {untagged}"


def test_generated_publish_py_passes_the_generated_mypy_settings(tmp_path: Path) -> None:
    """The publisher a scaffold gets must pass the mypy settings the same scaffold ships.

    The generated pyproject sets warn_return_any, and the generated publish.py returned the Any of
    json.loads from a function declared "object | None" (mypy no-any-return at scripts/publish.py).
    publish.py runs mypy as gate 3, so --prepare and --release-reviewed stopped there on a fresh
    scaffold. CPV runs mypy only on its own scripts, so nothing caught it.
    """
    pytest.importorskip("mypy")
    from generate_plugin_repo import gen_publish_py  # noqa: PLC0415

    params = PluginParams(
        name="demo-plugin",
        description="demo",
        author="Emasoft",
        author_email="demo@example.com",
        github_owner="Emasoft",
        marketplace="demo-mp",
    )
    target = tmp_path / "publish.py"
    target.write_text(gen_publish_py(params), encoding="utf-8")
    config = tmp_path / "mypy.ini"
    config.write_text("[mypy]\npython_version = 3.12\nwarn_return_any = True\nignore_missing_imports = True\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--config-file", str(config), "--cache-dir", str(tmp_path / ".mypy"), str(target)],
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert "no-any-return" not in result.stdout, result.stdout
    assert result.returncode == 0, result.stdout + result.stderr


def test_generated_changelog_config_skips_the_prepare_bump_commit(tmp_path: Path) -> None:
    """Issue 313: a second publish.py --prepare must not find a changelog change to commit.

    --prepare commits "chore: bump version to X". With the previous cliff.toml the next run
    regenerated CHANGELOG.md with that commit as an entry, so the staged diff was never empty and
    every rerun committed again. The generated cliff.toml now skips the bump commit.
    """
    import shutil  # noqa: PLC0415

    from generate_plugin_repo import gen_cliff_toml  # noqa: PLC0415

    cliff = shutil.which("git-cliff")
    if cliff is None:
        pytest.skip("git-cliff is not installed")
    params = PluginParams(
        name="demo-plugin",
        description="demo",
        author="Emasoft",
        author_email="demo@example.com",
        github_owner="Emasoft",
        marketplace="demo-mp",
    )
    (tmp_path / "cliff.toml").write_text(gen_cliff_toml(params), encoding="utf-8")
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Probe",
        "GIT_AUTHOR_EMAIL": "probe@example.com",
        "GIT_COMMITTER_NAME": "Probe",
        "GIT_COMMITTER_EMAIL": "probe@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, env=git_env, check=True, capture_output=True, timeout=60)

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "feat: add the widget")
    git("commit", "-q", "--allow-empty", "-m", "chore: bump version to 0.1.1", "-m", "Agent: demo-plugin")
    git("commit", "-q", "--allow-empty", "-m", "chore: bump version of ruff")
    result = subprocess.run(
        [cliff, "--config", "cliff.toml", "--tag", "v0.1.1"],
        cwd=tmp_path,
        env=git_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "add the widget" in result.stdout.lower(), result.stdout
    assert "bump version of ruff" in result.stdout.lower(), result.stdout
    assert "bump version to" not in result.stdout.lower(), result.stdout
