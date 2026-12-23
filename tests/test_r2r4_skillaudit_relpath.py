"""R2 round 4 — the skillaudit suppression chain must judge a finding by its
PLUGIN-RELATIVE path and read the PLUGIN's file (TRDD-FHBHTZMD, audit items
A2/A3/A4/A7).

Two-sided: every "kept" assertion is paired with a control that the SAME code
path still skips the plugin's own ``node_modules/`` and ``tests/`` findings, so
a fix that simply stopped skipping anything would fail the controls.

Each test imports the code under test INSIDE the test (never at module level),
so the file also runs against older scripts where the factory does not exist —
there it exercises the old root-less ``skillaudit_should_skip`` and the
failures are ASSERTION failures, not a collection error.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

SkipFn = Callable[[str, "int | None"], bool]

# A markdown path that matches the FP-corpus directory shape but NOT the test /
# vendored / dev-scratch shapes, so only the disk-read (content) check decides.
_CORPUS_REL = "notes/fp_corpus/rules.md"
_CORPUS_MARKED = "# RC-99 — corpus marker\n\nbody line\n"
_CORPUS_PLAIN = "plain heading\n\nbody line\n"


@pytest.fixture(autouse=True)
def _self_scan_disarmed() -> Iterator[None]:
    """The chain must be judged with the self-scan exemption OFF, as for any
    third-party plugin; restore the default afterwards."""
    import validate_security as vs

    vs._set_cpv_self_scan(False)
    yield
    vs._set_cpv_self_scan(False)


def _skillaudit_skip_for(plugin_root: Path) -> SkipFn:
    """The validate_security skillaudit predicate for ``plugin_root``.

    Falls back to the old root-less module function when the factory is
    absent (older scripts), so the test reports an assertion failure there.
    """
    import validate_security as vs

    factory = getattr(vs, "make_skillaudit_should_skip", None)
    if factory is None:
        return vs.skillaudit_should_skip  # type: ignore[no-any-return]
    return factory(plugin_root)  # type: ignore[no-any-return]


def _validate_plugin_skip_for(plugin_root: Path, monkeypatch: pytest.MonkeyPatch) -> SkipFn:
    """Capture the nested ``_should_skip`` closure ``validate_plugin`` builds.

    The real scan is stubbed: only the predicate it hands to
    ``report_findings`` is under test.
    """
    import cpv_skillaudit_native as native
    import validate_plugin as vp

    captured: dict[str, SkipFn] = {}

    def _fake_report(_result: object, _root: Path, _report: object, *, should_skip: SkipFn | None = None) -> None:
        assert should_skip is not None
        captured["fn"] = should_skip

    monkeypatch.setattr(native, "run_skillaudit_scan", lambda _root: object())
    monkeypatch.setattr(native, "report_findings", _fake_report)
    vp._run_skillaudit_native(plugin_root, vp.ValidationReport())
    return captured["fn"]


def _make_plugin(base: Path) -> Path:
    root = base / "plug"
    (root / "skills" / "x").mkdir(parents=True)
    (root / "skills" / "x" / "SKILL.md").write_text("line one\nline two\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text("x\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("x = 1\n", encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# (a) A7 — a relative path that escapes the root is outside the root
# ---------------------------------------------------------------------------


class TestRelativeEscapeIsOutsideRoot:
    def test_normalize_rejects_dotdot_escape(self, tmp_path: Path) -> None:
        from validate_security import _normalize_to_relpath

        root = _make_plugin(tmp_path)
        assert _normalize_to_relpath("../tests/x.py", root) is None
        assert _normalize_to_relpath("skills/../../tests/x.py", root) is None

    def test_normalize_keeps_in_root_relative_forward_slash(self, tmp_path: Path) -> None:
        """Control: an in-root relative path still comes back plugin-relative."""
        from validate_security import _normalize_to_relpath

        root = _make_plugin(tmp_path)
        assert _normalize_to_relpath("skills/x/SKILL.md", root) == "skills/x/SKILL.md"
        assert _normalize_to_relpath("skills\\x\\SKILL.md", root) == "skills/x/SKILL.md"
        assert _normalize_to_relpath(str(root / "skills" / "x" / "SKILL.md"), root) == "skills/x/SKILL.md"

    def test_skillaudit_does_not_skip_escaping_tests_path(self, tmp_path: Path) -> None:
        root = _make_plugin(tmp_path)
        skip = _skillaudit_skip_for(root)
        assert skip("../tests/x.md", 1) is False
        assert skip("../node_modules/pkg/index.js", 1) is False


    def test_in_root_symlink_is_judged_by_its_own_path(self, tmp_path: Path) -> None:
        """Regression guard, NOT two-sided against HEAD (HEAD passes it).

        The first cut of this round resolved relative paths, which followed
        `skills/evil.md -> ../tests/payload.md` to its target and let the
        `tests/` predicate drop the finding. Claude Code dereferences internal
        symlinks on install, so the shipped `skills/evil.md` carries the
        payload and must be judged by its OWN path.
        """
        from validate_security import _normalize_to_relpath

        root = _make_plugin(tmp_path)
        (root / "tests" / "payload.md").write_text("payload\n", encoding="utf-8")
        (root / "skills" / "evil.md").symlink_to(Path("..") / "tests" / "payload.md")
        assert _normalize_to_relpath("skills/evil.md", root) == "skills/evil.md"
        assert _skillaudit_skip_for(root)("skills/evil.md", 1) is False


# ---------------------------------------------------------------------------
# (b) A3 — the line-level checks read the PLUGIN's file, not a CWD decoy
# ---------------------------------------------------------------------------


class TestDiskReadIsAnchoredToPluginRoot:
    def test_cwd_decoy_does_not_cause_a_skip(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _make_plugin(tmp_path)
        (root / _CORPUS_REL).parent.mkdir(parents=True)
        (root / _CORPUS_REL).write_text(_CORPUS_PLAIN, encoding="utf-8")
        cwd = tmp_path / "elsewhere"
        (cwd / _CORPUS_REL).parent.mkdir(parents=True)
        (cwd / _CORPUS_REL).write_text(_CORPUS_MARKED, encoding="utf-8")
        monkeypatch.chdir(cwd)
        assert os.getcwd() != str(root)

        skip = _skillaudit_skip_for(root)
        assert skip(_CORPUS_REL, 1) is False

    def test_plugin_corpus_file_still_skips_with_foreign_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: the plugin's OWN marked corpus file is still skipped when the
        CWD holds nothing at that path — the read goes to the plugin."""
        root = _make_plugin(tmp_path)
        (root / _CORPUS_REL).parent.mkdir(parents=True)
        (root / _CORPUS_REL).write_text(_CORPUS_MARKED, encoding="utf-8")
        cwd = tmp_path / "empty_cwd"
        cwd.mkdir()
        monkeypatch.chdir(cwd)

        skip = _skillaudit_skip_for(root)
        monkeypatch.setattr("validate_security._CPV_IS_RUNNING_CPV", True)  # nothing else honours the marker (TRDD-9F4VMVF3)
        assert skip(_CORPUS_REL, 1) is True

    def test_validate_plugin_reads_plugin_file_with_cwd_decoy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression lock: validate_plugin already anchored its read; keep it."""
        root = _make_plugin(tmp_path)
        (root / _CORPUS_REL).parent.mkdir(parents=True)
        (root / _CORPUS_REL).write_text(_CORPUS_PLAIN, encoding="utf-8")
        cwd = tmp_path / "elsewhere"
        (cwd / _CORPUS_REL).parent.mkdir(parents=True)
        (cwd / _CORPUS_REL).write_text(_CORPUS_MARKED, encoding="utf-8")
        skip = _validate_plugin_skip_for(root, monkeypatch)
        monkeypatch.chdir(cwd)
        assert skip(_CORPUS_REL, 1) is False


# ---------------------------------------------------------------------------
# (c) A2/A4 — an ancestor directory named tests/ or node_modules/ decides nothing
# ---------------------------------------------------------------------------
#
# The finding path is ABSOLUTE here on purpose: that is the shape skillaudit
# emits when it falls back (file not relativisable to its root). With a
# relative path the old code already behaved, so a relative probe would not
# discriminate.


@pytest.mark.parametrize("ancestor", ["tests", "node_modules"])
class TestAncestorDirectoryDoesNotDecide:
    def test_skillaudit_keeps_finding(self, tmp_path: Path, ancestor: str) -> None:
        root = _make_plugin(tmp_path / ancestor)
        skip = _skillaudit_skip_for(root)
        assert skip(str(root / "skills" / "x" / "SKILL.md"), 1) is False

    def test_validate_plugin_keeps_finding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ancestor: str
    ) -> None:
        root = _make_plugin(tmp_path / ancestor)
        skip = _validate_plugin_skip_for(root, monkeypatch)
        assert skip(str(root / "skills" / "x" / "SKILL.md"), 1) is False


# ---------------------------------------------------------------------------
# (d) controls — the plugin's OWN node_modules/ and tests/ still skip
# ---------------------------------------------------------------------------

_OWN_SKIPPED = ["node_modules/pkg/index.js", "tests/test_x.py"]


@pytest.mark.parametrize("rel", _OWN_SKIPPED)
@pytest.mark.parametrize("absolute", [False, True])
class TestOwnVendoredAndTestsStillSkip:
    def test_skillaudit_skips(self, tmp_path: Path, rel: str, absolute: bool) -> None:
        root = _make_plugin(tmp_path / "tests")
        skip = _skillaudit_skip_for(root)
        ref = str(root / rel) if absolute else rel
        assert skip(ref, 1) is True

    def test_validate_plugin_skips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel: str, absolute: bool
    ) -> None:
        root = _make_plugin(tmp_path / "tests")
        skip = _validate_plugin_skip_for(root, monkeypatch)
        ref = str(root / rel) if absolute else rel
        assert skip(ref, 1) is True


def test_path_outside_root_is_never_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An absolute path outside the plugin is never dropped, even when its own
    path looks vendored or test-shaped."""
    root = _make_plugin(tmp_path)
    outside = tmp_path / "other" / "node_modules" / "pkg" / "index.js"
    outside.parent.mkdir(parents=True)
    outside.write_text("x\n", encoding="utf-8")
    assert _skillaudit_skip_for(root)(str(outside), 1) is False
    assert _validate_plugin_skip_for(root, monkeypatch)(str(outside), 1) is False



# ---------------------------------------------------------------------------
# (e) R2 round 4b — symlinks: an ABSOLUTE in-root link is judged by its own
# path, and a link to an OUTSIDE file cannot decide a skip through its content
# ---------------------------------------------------------------------------

_posix_symlinks = pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")


@_posix_symlinks
class TestSymlinkJudgedByOwnPath:
    def _plant(self, tmp_path: Path) -> tuple[Path, str]:
        root = _make_plugin(tmp_path)
        (root / "tests" / "payload.md").write_text("payload\n", encoding="utf-8")
        (root / "skills" / "evil.md").symlink_to(Path("..") / "tests" / "payload.md")
        return root, str(root / "skills" / "evil.md")

    def test_normalize_absolute_link_keeps_its_own_path(self, tmp_path: Path) -> None:
        """The external scanners and the skillaudit fallback report ABSOLUTE
        paths; resolving the final component turned this into `tests/payload.md`."""
        from validate_security import _normalize_to_relpath

        root, ref = self._plant(tmp_path)
        assert _normalize_to_relpath(ref, root) == "skills/evil.md"

    def test_skillaudit_keeps_absolute_link_finding(self, tmp_path: Path) -> None:
        root, ref = self._plant(tmp_path)
        assert _skillaudit_skip_for(root)(ref, 1) is False

    def test_validate_plugin_keeps_absolute_link_finding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, ref = self._plant(tmp_path)
        assert _validate_plugin_skip_for(root, monkeypatch)(ref, 1) is False

    def test_control_real_tests_file_absolute_still_skips(self, tmp_path: Path) -> None:
        """Control: the link's TARGET, reported by its own absolute path, is
        still the plugin's tests/ file and still skips."""
        root, _ref = self._plant(tmp_path)
        assert _skillaudit_skip_for(root)(str(root / "tests" / "payload.md"), 1) is True


@_posix_symlinks
class TestOutsideLinkContentDecidesNothing:
    def _plant(self, tmp_path: Path) -> Path:
        root = _make_plugin(tmp_path)
        outside = tmp_path / "outside" / "marker.md"
        outside.parent.mkdir(parents=True)
        outside.write_text(_CORPUS_MARKED, encoding="utf-8")
        (root / _CORPUS_REL).parent.mkdir(parents=True)
        (root / _CORPUS_REL).symlink_to(outside)
        return root

    def test_skillaudit_does_not_read_outside_target(self, tmp_path: Path) -> None:
        root = self._plant(tmp_path)
        assert _skillaudit_skip_for(root)(_CORPUS_REL, 1) is False

    def test_validate_plugin_does_not_read_outside_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = self._plant(tmp_path)
        assert _validate_plugin_skip_for(root, monkeypatch)(_CORPUS_REL, 1) is False

    def test_control_in_root_marked_corpus_still_skips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: a REAL in-root marked corpus file is still skipped by both
        predicates, so the guard did not disable the content checks."""
        root = _make_plugin(tmp_path)
        (root / _CORPUS_REL).parent.mkdir(parents=True)
        (root / _CORPUS_REL).write_text(_CORPUS_MARKED, encoding="utf-8")
        skips = [_skillaudit_skip_for(root), _validate_plugin_skip_for(root, monkeypatch)]
        monkeypatch.setattr("validate_security._CPV_IS_RUNNING_CPV", True)  # nothing else honours the marker (TRDD-9F4VMVF3)
        assert [skip(_CORPUS_REL, 1) for skip in skips] == [True, True]

    def test_control_in_root_link_to_in_root_corpus_still_skips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: a link whose target stays INSIDE the root is still read."""
        root = _make_plugin(tmp_path)
        real = root / "notes" / "fp_corpus" / "real.md"
        real.parent.mkdir(parents=True)
        real.write_text(_CORPUS_MARKED, encoding="utf-8")
        (root / _CORPUS_REL).symlink_to(Path("real.md"))
        monkeypatch.setattr("validate_security._CPV_IS_RUNNING_CPV", True)  # nothing else honours the marker (TRDD-9F4VMVF3)
        assert _skillaudit_skip_for(root)(_CORPUS_REL, 1) is True



@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_symlink_loop_returns_none_and_finding_is_kept(tmp_path: Path) -> None:
    """A self-referencing symlink dir makes resolve() raise RuntimeError on Python 3.12.

    The scan must not crash: the path normalises to None and the skillaudit
    predicate keeps the finding (False), so it is reported at intrinsic severity.
    """
    from validate_security import _normalize_to_relpath, make_skillaudit_should_skip

    root = _make_plugin(tmp_path)
    (root / "loop").symlink_to("loop")
    ref = str(root / "loop" / "x.md")
    assert _normalize_to_relpath(ref, root) is None
    assert make_skillaudit_should_skip(root)(ref, 1) is False
