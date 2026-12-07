"""Issue 318 regression: a freshly generated plugin (the CPV "canon") must pass CPV's own strict scan.

Issue 318: an unmodified canon raised ruff I001 in CPV's own strict validation, because
the generated publish.py carried a one-line import longer than ruff's isolated default
line length (88). Nothing in the suite scaffolded a real plugin, committed it and ran the
publisher's own entry point on it, so the defect shipped. This file does exactly that:

1. render the scaffold with the real generator and write every file with its exec bit;
2. make it a real one-commit git repository, like a published plugin;
3. run ``scripts/validate_plugin.py <dir> --strict`` (the entry point publish.py and CI call)
   and require zero CRITICAL, MAJOR, MINOR and NIT findings;
4. a positive control: break the scaffold's publish.py imports and require the same run to
   report a blocking finding, so the zero assertion cannot pass vacuously.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, generate_all_files  # noqa: E402

VALIDATOR = SCRIPTS / "validate_plugin.py"

# validate_plugin.py prints one summary line: "CRITICAL=0 MAJOR=0 MINOR=0 NIT=0 WARNING=0 ..."
# Anchored on the SUMMARY line, so a count printed inside a finding message cannot be read instead.
_COUNT_RE = {sev: re.compile(rf"^SUMMARY:.*\b{sev}=(\d+)", re.MULTILINE) for sev in ("CRITICAL", "MAJOR", "MINOR", "NIT")}


def _params() -> PluginParams:
    return PluginParams(
        name="sample-plugin",
        description="A sample plugin that exists only to be scanned",
        author="Emasoft",
        author_email="713559+Emasoft@users.noreply.github.com",
        github_owner="Emasoft",
        marketplace="emasoft-plugins",
    )


def _git(repo: Path, *args: str) -> None:
    # core.hooksPath=/dev/null only stops the test host's machine-global git hooks from
    # running inside this throwaway fixture repository; it does not touch the code under test.
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null", *args]
    subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True)


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _strict_scan(repo: Path) -> tuple[dict[str, int], str]:
    """Run the strict validation as a child process and return (severity counts, stdout+stderr).

    The suite-wide conftest already sets the one sanctioned dev integrity skip for the whole
    process tree; nothing else is set here.
    """
    result = subprocess.run(
        [sys.executable, str(VALIDATOR), str(repo), "--strict", "--no-color"],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    output = result.stdout + "\n--- stderr ---\n" + result.stderr
    counts: dict[str, int] = {}
    for sev, rx in _COUNT_RE.items():
        match = rx.search(result.stdout)
        # A missing summary line means the validator did not finish: count it as a failure, never as zero.
        counts[sev] = int(match.group(1)) if match else -1
    return counts, output


@pytest.fixture
def canon_repo(tmp_path: Path) -> Path:
    """A real generated plugin, committed once in a real git repository."""
    repo = tmp_path / "sample-plugin"
    for rel, content, is_exec in generate_all_files(_params()):
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        if is_exec:
            dest.chmod(0o755)
    _git(repo, "init", "-b", "main")
    _commit_all(repo, "init")
    return repo


def test_canon_has_no_finding_in_the_strict_self_scan(canon_repo: Path) -> None:
    counts, output = _strict_scan(canon_repo)
    assert counts == {"CRITICAL": 0, "MAJOR": 0, "MINOR": 0, "NIT": 0}, (
        f"a freshly generated plugin must be clean under validate_plugin.py --strict; counts={counts}\n{output}"
    )


def test_positive_control_unsorted_import_is_reported(canon_repo: Path) -> None:
    publish = canon_repo / "scripts" / "publish.py"
    with publish.open("a", encoding="utf-8") as fh:
        fh.write("\nimport os,sys\n")
    _commit_all(canon_repo, "break the imports")
    counts, output = _strict_scan(canon_repo)
    # any(v > 0): a -1 sentinel (summary line missing) must not count as, or cancel, a finding.
    assert any(v > 0 for v in counts.values()), (
        f"the strict scan did not report the unsorted import; counts={counts}\n{output}"
    )
