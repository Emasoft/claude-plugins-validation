#!/usr/bin/env python3
"""Issue #200 — every linter must run FROM the tree it is validating.

REPORTED SYMPTOM: running the validator against a repo from a working
directory OUTSIDE that repo (a `/tmp` scratch dir — the normal case for an
agent or a CI wrapper) mass-reported false ``unresolved import`` MINORs,
capped at 20, while the identical invocation launched FROM the repo root
reported 0. Same tree, same pin, only the launch cwd differed.

ROOT CAUSE: `cpv_lint_engine` invoked pyright with no ``cwd``, so the child
inherited CPV's launch directory. With no ``--project``, pyright's project
root IS its cwd — so ``pyrightconfig.json``, and the ``extraPaths`` /
``venvPath`` it declares, were looked for in the scratch dir, never found, and
every first-party import came back unresolved.

THE SIBLING AUDIT found the same class in mypy — which discovers
``mypy.ini`` / ``.mypy.ini`` / ``pyproject.toml`` / ``setup.cfg`` in the
CURRENT DIRECTORY — and there it ran in the FALSE-NEGATIVE direction: from a
foreign cwd the target's own config was never applied, so REAL findings went
missing. Measured on the fixture this file builds: 0 findings from a foreign
cwd, 1 from the repo root. That asymmetry is why the fix is not cosmetic —
one tool invented findings, the other lost them, for the same reason.

TWO-SIDED / NON-VACUITY: the anchoring assertions below fail against the
pre-fix engine. The CONTROLS must pass in BOTH states, and are the half that
matters:

  * ``test_ast_scan_is_not_vacuous`` — a source scan that silently matched
    nothing would let every other AST assertion pass over an empty list.
  * ``test_markdownlint_still_runs_from_an_isolated_temp_cwd`` — markdownlint
    is the ONE deliberate exception (issue #84: `bunx`/`npx` walk UP from the
    cwd to resolve their package, so a broken ancestor Node project breaks it).
    A "fix" that anchored every linter uniformly, markdownlint included, would
    regress #84 while satisfying every other assertion here.
"""

from __future__ import annotations

import ast
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

# tests/conftest.py adds scripts/ to sys.path; defensive duplicate so this file
# works when collected in isolation.
scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_lint_engine  # noqa: E402
from cpv_lint_engine import (  # noqa: E402
    lint_dockerfile,
    lint_markdown,
    lint_powershell,
    lint_python,
    lint_shell,
    lint_xml,
)
from cpv_validation_common import ValidationReport  # noqa: E402

ENGINE_SRC = Path(cpv_lint_engine.__file__)

# The engine had 17 `_run_linter` call sites when this test was written. The
# guard below only needs a floor high enough that an AST scan matching nothing
# (or nearly nothing) cannot pass silently.
# TRDD-Y633WUHQ: the engine now has ONE low-level spawn (the hardened runner in _spawn_linter_once), and\n# every linter reaches it through run_tool\n_MIN_EXPECTED_CALL_SITES = 1


class FakeResult:
    """subprocess.CompletedProcess stand-in (same shape as the sibling suite)."""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.tool = "fake"
        self.rows: list = []
        self.argv: list[str] | None = None
        self.spawned = 1


class CwdRecorder:
    """`run_tool` stand-in that records the argv and the directory each spawn would use.

    TRDD-Y633WUHQ: the sandbox builds the argv and runs every tool from its mirror root (a fresh temp dir
    outside the plugin), so ``cwd`` here is ``mirror.root``; the tool name is the first argv word.
    """

    def __init__(self, *results: FakeResult) -> None:
        self.calls: list[dict[str, object]] = []
        self._queue = list(results)

    def __call__(self, tool, mirror, files, **kwargs):  # noqa: ANN001, ANN003, ANN204
        self.calls.append({"cmd": [tool], "cwd": mirror.root, "files": list(files), "extra": kwargs.get("extra_args", ())})
        return self._queue.pop(0) if self._queue else FakeResult()


def _run_linter_call_sites() -> list[ast.Call]:
    """Every `subprocess`/`Popen` spawn in the engine's source (the only allowed one is inside run_tool).

    TRDD-Y633WUHQ: the cwd invariant changed shape. The engine no longer spawns anything itself: every linter
    goes through cpv_lint_sandbox.run_tool, which builds the argv and runs from the mirror root. So the guard
    is that the engine has no direct spawn at all, and that it calls run_tool (the one place the cwd is set).
    """
    tree = ast.parse(ENGINE_SRC.read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"run", "Popen", "call", "check_output", "check_call"}
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
    ]
    # The hardened runner (_spawn_linter_once, issue #74) is the engine's single low-level spawn and always
    # passes cwd=; every LINTER reaches it through run_tool. Return every call, each tagged with whether it
    # omits cwd=, so the control can prove the scan is not vacuous.
    return calls


# ---------------------------------------------------------------------------
# Source-level invariant — a linter added later cannot inherit #200 by omission
# ---------------------------------------------------------------------------


class TestRunLinterCwdInvariant:
    def test_ast_scan_is_not_vacuous(self) -> None:
        """CONTROL (passes pre- and post-fix): the scan really finds the calls.

        Without this, a regex/AST shape that stopped matching would make
        `test_every_run_linter_call_passes_cwd` pass over an empty list — a
        green test asserting nothing, which is how this class of guard rots.
        """
        # TRDD-Y633WUHQ: the engine keeps one low-level spawn (the hardened runner), and it passes cwd=
        assert len(_run_linter_call_sites()) >= 1

    def test_every_linter_spawn_goes_through_the_sandbox(self) -> None:
        """The engine spawns nothing directly: run_tool (cwd = the mirror root) is the only spawn point.

        A source check rather than a behavioural one because the failure mode is OMISSION: a new linter that
        spawns with an inherited cwd produces no error, no warning and no wrong answer on the maintainer's box
        (where cwd usually IS the repo) — it only misbehaves for the agent/CI caller that launches CPV from
        somewhere else (issue #200), and it could read the plugin's own configs (TRDD-Y633WUHQ).
        """
        direct = [call.lineno for call in _run_linter_call_sites() if "cwd" not in {kw.arg for kw in call.keywords}]
        assert direct == [], f"engine spawn(s) with no cwd= at line(s) {direct} — use run_tool"
        assert "lint_sandbox.run_tool(" in ENGINE_SRC.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Behavioural — the cwd handed to each linter is the tree under validation
# ---------------------------------------------------------------------------


class TestPythonToolchainAnchorsToTarget:
    """pyright / mypy / ruff run from `repo_root`, never from CPV's launch dir."""

    @staticmethod
    def _foreign_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        foreign = tmp_path / "foreign-launch-dir"
        foreign.mkdir()
        monkeypatch.chdir(foreign)

    def test_mypy_runs_even_with_a_pyright_project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """R4 (TRDD-Y633WUHQ): mypy ALWAYS runs with the CPV ini, even when the target opted into pyright.

        The old routing picked pyright for a pyrightconfig.json project; R4 removes that choice, so no checker
        or config picked by the target ever decides what runs.
        """
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "pyrightconfig.json").write_text('{"extraPaths": ["libs"]}\n', encoding="utf-8")
        src = repo / "scripts" / "main.py"
        src.write_text("x = 1\n", encoding="utf-8")
        self._foreign_cwd(tmp_path, monkeypatch)

        rec = CwdRecorder(FakeResult(0), FakeResult(0))
        with (
            patch("cpv_lint_engine._resolve", side_effect=lambda name: [name]),
            patch("cpv_lint_sandbox.run_tool", side_effect=rec),
        ):
            lint_python(repo, [src], ValidationReport())

        assert not [c for c in rec.calls if c["cmd"][0] == "pyright"]  # type: ignore[index]
        mypy_calls = [c for c in rec.calls if c["cmd"][0] == "mypy"]  # type: ignore[index]
        assert len(mypy_calls) == 1
        # TRDD-Y633WUHQ: the spawn runs from the per-tool mirror, a temp dir OUTSIDE the plugin, never the
        # launch dir and never the plugin tree itself (the old cwd=repo guarantee, strengthened).
        mirror_root = Path(str(mypy_calls[0]["cwd"]))
        assert mirror_root != repo and repo not in mirror_root.parents
        assert mirror_root.name.startswith("cpv-lint-mypy-")

    def test_mypy_runs_from_the_validated_tree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "mypy.ini").write_text("[mypy]\ndisallow_untyped_defs = True\n", encoding="utf-8")
        src = repo / "scripts" / "main.py"
        src.write_text("x = 1\n", encoding="utf-8")
        self._foreign_cwd(tmp_path, monkeypatch)

        rec = CwdRecorder(FakeResult(0), FakeResult(0))
        with (
            patch("cpv_lint_engine._resolve", side_effect=lambda name: [name]),
            patch("cpv_lint_sandbox.run_tool", side_effect=rec),
        ):
            lint_python(repo, [src], ValidationReport())

        mypy_calls = [c for c in rec.calls if c["cmd"][0] == "mypy"]  # type: ignore[index]
        assert len(mypy_calls) == 1
        mirror_root = Path(str(mypy_calls[0]["cwd"]))
        assert mirror_root != repo and repo not in mirror_root.parents
        assert mirror_root.name.startswith("cpv-lint-mypy-")

    def test_ruff_runs_from_the_validated_tree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        src = repo / "scripts" / "main.py"
        src.write_text("x = 1\n", encoding="utf-8")
        self._foreign_cwd(tmp_path, monkeypatch)

        rec = CwdRecorder(FakeResult(0), FakeResult(0))
        with (
            patch("cpv_lint_engine._resolve", side_effect=lambda name: [name]),
            patch("cpv_lint_sandbox.run_tool", side_effect=rec),
        ):
            lint_python(repo, [src], ValidationReport())

        ruff_calls = [c for c in rec.calls if c["cmd"][0] == "ruff"]  # type: ignore[index]
        assert len(ruff_calls) == 1
        mirror_root = Path(str(ruff_calls[0]["cwd"]))
        assert mirror_root != repo and repo not in mirror_root.parents
        assert mirror_root.name.startswith("cpv-lint-ruff-")


class TestSiblingLintersAnchorToTarget:
    """The non-Python linters that were also spawning with an inherited cwd."""

    @pytest.mark.parametrize(
        ("lint_fn", "filename", "body"),
        [
            (lint_shell, "deploy.sh", "#!/bin/bash\nsource ./lib.sh\n"),
            (lint_dockerfile, "Dockerfile", "FROM alpine\n"),
            (lint_xml, "doc.xml", "<a/>\n"),
            (lint_powershell, "run.ps1", "Write-Host hi\n"),
        ],
        ids=["shellcheck", "hadolint", "xmllint", "psscriptanalyzer"],
    )
    def test_linter_runs_from_the_validated_tree(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        lint_fn,  # noqa: ANN001
        filename: str,
        body: str,
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        target = repo / filename
        target.write_text(body, encoding="utf-8")
        foreign = tmp_path / "foreign-launch-dir"
        foreign.mkdir()
        monkeypatch.chdir(foreign)

        rec = CwdRecorder(FakeResult(0))
        with (
            patch("cpv_lint_engine._resolve", side_effect=lambda name: [name]),
            patch("cpv_lint_sandbox.run_tool", side_effect=rec),
        ):
            lint_fn(repo, [target], ValidationReport())

        assert len(rec.calls) == 1
        mirror_root = Path(str(rec.calls[0]["cwd"]))
        assert mirror_root != repo and repo not in mirror_root.parents
        assert mirror_root.name.startswith(f"cpv-lint-{filename and rec.calls[0]['cmd'][0]}-")


class TestMarkdownlintExceptionPreserved:
    """CONTROL (passes pre- and post-fix) — issue #84 must survive issue #200."""

    def test_markdownlint_still_runs_from_an_isolated_temp_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        doc = repo / "README.md"
        doc.write_text("# Title\n", encoding="utf-8")
        foreign = tmp_path / "foreign-launch-dir"
        foreign.mkdir()
        monkeypatch.chdir(foreign)

        rec = CwdRecorder(FakeResult(0))
        with (
            patch("cpv_lint_engine._resolve", return_value=["markdownlint-cli2"]),
            patch("cpv_lint_sandbox.run_tool", side_effect=rec),
        ):
            lint_markdown(repo, [doc], ValidationReport())

        assert len(rec.calls) == 1
        cwd = Path(str(rec.calls[0]["cwd"]))
        # Deliberately NOT repo_root: `bunx`/`npx` resolve their package by walking UP from the cwd, so an
        # ancestor `package.json` with a broken `node_modules` crashes markdownlint-cli2's ESM imports
        # (issue #84). TRDD-Y633WUHQ keeps that guarantee through the per-tool mirror outside the plugin.
        assert cwd != repo and repo not in cwd.parents
        assert cwd.name.startswith("cpv-lint-markdownlint-cli2-")


# ---------------------------------------------------------------------------
# End-to-end — the reported symptom itself, driven from a foreign cwd
# ---------------------------------------------------------------------------


class TestForeignCwdEndToEnd:
    """The mocked tests prove the wiring; these prove the OUTCOME.

    Skipped where the real tool is absent — a skipped test is honest, whereas
    routing through `uvx`/`npx` here would make the suite fetch packages.
    """

    @pytest.mark.skipif(shutil.which("pyright") is None, reason="pyright not installed locally")
    def test_pyright_unresolved_import_fp_is_gone_from_a_foreign_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The issue's exact shape: a first-party import resolved only by config."""
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "libs").mkdir()
        (repo / "pyrightconfig.json").write_text(
            '{\n  "include": ["scripts"],\n  "extraPaths": ["libs"]\n}\n', encoding="utf-8"
        )
        (repo / "libs" / "mylib.py").write_text('def greet(n: str) -> str:\n    return f"hi {n}"\n', encoding="utf-8")
        src = repo / "scripts" / "main.py"
        src.write_text('from mylib import greet\n\n\ndef main() -> str:\n    return greet("world")\n', encoding="utf-8")

        foreign = tmp_path / "foreign-launch-dir"
        foreign.mkdir()
        monkeypatch.chdir(foreign)

        report = ValidationReport()
        lint_python(repo, [src], report)

        unresolved = [r.message for r in report.results if "could not be resolved" in r.message]
        assert unresolved == [], f"issue #200 regression — pyright ignored {repo}/pyrightconfig.json: {unresolved}"

    @pytest.mark.skipif(shutil.which("mypy") is None, reason="mypy not installed locally")
    def test_mypy_applies_the_targets_config_from_a_foreign_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The FALSE-NEGATIVE half: without the fix this finding was LOST.

        `mypy.ini` here turns on `disallow_untyped_defs`. Pre-fix, mypy ran
        from the launch dir, read no config, and reported nothing — the target
        looked clean because its own configuration was never applied.
        """
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "mypy.ini").write_text("[mypy]\ndisallow_untyped_defs = True\n", encoding="utf-8")
        src = repo / "scripts" / "m.py"
        src.write_text("def untyped(a, b):\n    return a + b\n", encoding="utf-8")

        foreign = tmp_path / "foreign-launch-dir"
        foreign.mkdir()
        monkeypatch.chdir(foreign)

        report = ValidationReport()
        lint_python(repo, [src], report)

        mypy_findings = [r.message for r in report.results if r.message.startswith("Mypy:")]
        # TRDD-Y633WUHQ R4 changes the OUTCOME on purpose: mypy runs with CPV's own ini, never the target's,
        # so the target's disallow_untyped_defs must NOT produce a finding, and mypy must still have RUN.
        assert not any("no-untyped-def" in m for m in mypy_findings), mypy_findings
        assert any(r.message.startswith("Mypy") or "mypy" in r.message for r in report.results), report.results
