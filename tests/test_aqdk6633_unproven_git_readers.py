"""TRDD-AQDK6633 box 4: a .git that proves nothing is read like no git.

Owner ruling: a .git with no commit or no tracked file gives no evidence of what
ships, so every file is scanned and nothing is suppressed. Each test drives one
reader on an unproven tree; the ``*_real_repository`` controls keep a gate that
always answers "unproven" from passing.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "tests"))

import cpv_validation_common as cvc  # noqa: E402
import validate_security as vs  # noqa: E402
from _aqdk6633_fixtures import (  # noqa: E402,F401
    _REAL_RUN,
    _REAL_WHICH,
    git,
    init_repo,
    isolated_git_env,
)

pytestmark = pytest.mark.usefixtures("isolated_git_env")

# Both shapes of a repository that proves nothing.
UNPROVEN = ["init_only", "staged_no_commit"]
# The pattern-only readers never ran git, so they also need the tree an unpacked archive gets.
IGNORE_SHAPES = [*UNPROVEN, "distrusted"]

LEAK = "path = /home/zqxwvu/project/secret.txt\n"


def put(root: Path, rel: str, body: str = "x\n") -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


def shape_repo(root: Path, shape: str) -> None:
    """Turn the files already in ``root`` into the requested repository shape."""
    init_repo(root)
    if shape == "init_only":
        return
    git(root, "add", "README.md", ".gitignore")
    if shape != "staged_no_commit":
        git(root, "commit", "-qm", "c")
    if shape == "distrusted":
        cvc.distrust_git_in(root)


def tree(tmp_path: Path, shape: str, *files: tuple[str, str], ignore: str = "hidden/\n") -> Path:
    root = tmp_path / "plugin"
    root.mkdir()
    put(root, "README.md", "readme\n")
    put(root, ".gitignore", ignore)
    for rel, body in files:
        put(root, rel, body)
    shape_repo(root, shape)
    return root


# ── gitignored_unshipped_paths ────────────────────────────────────────────────


@pytest.mark.parametrize("shape", UNPROVEN)
def test_unshipped_set_is_empty_when_git_proves_nothing(tmp_path: Path, shape: str) -> None:
    root = tree(tmp_path, shape, ("hidden/a.py", "x\n"))
    assert cvc.gitignored_unshipped_paths(root) == set()


def test_unshipped_set_real_repository(tmp_path: Path) -> None:
    root = tree(tmp_path, "committed", ("hidden/a.py", "x\n"))
    assert cvc.gitignored_unshipped_paths(root) == {"hidden"}


def test_unshipped_set_stays_none_without_git(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    root.mkdir()
    assert cvc.gitignored_unshipped_paths(root) is None


# ── is_vendored_path / is_untracked_in_git ────────────────────────────────────


@pytest.mark.parametrize("shape", UNPROVEN)
def test_nothing_is_vendored_or_untracked_when_git_proves_nothing(tmp_path: Path, shape: str) -> None:
    root = tree(tmp_path, shape, ("node_modules/a.js", "x\n"))
    assert cvc.is_vendored_path("node_modules/a.js", root) is False
    assert cvc.is_untracked_in_git("node_modules", root) is False


def test_vendored_and_untracked_real_repository(tmp_path: Path) -> None:
    root = tree(tmp_path, "committed", ("node_modules/a.js", "x\n"))
    assert cvc.is_vendored_path("node_modules/a.js", root) is True
    assert cvc.is_untracked_in_git("node_modules", root) is True


# ── _is_vendored_root_dir (gitlink exemption) ─────────────────────────────────


def _add_gitlink(root: Path) -> None:
    (root / "sub").mkdir()
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")


def test_uncommitted_gitlink_exempts_no_root_dir(tmp_path: Path) -> None:
    root = tree(tmp_path, "staged_no_commit")
    _add_gitlink(root)
    assert cvc._is_vendored_root_dir("sub", root) is False


def test_committed_gitlink_exempts_root_dir(tmp_path: Path) -> None:
    root = tree(tmp_path, "committed")
    _add_gitlink(root)
    git(root, "commit", "-qm", "link")
    assert cvc._is_vendored_root_dir("sub", root) is True


# ── cpv_ship_canon._shipped_files ─────────────────────────────────────────────


@pytest.mark.parametrize("shape", UNPROVEN)
def test_shipped_files_lists_every_file_when_git_proves_nothing(tmp_path: Path, shape: str) -> None:
    from cpv_ship_canon import _shipped_files  # noqa: PLC0415

    root = tree(tmp_path, shape, ("node_modules/a.js", "x\n"), ("extra.py", "x\n"))
    assert {"README.md", "extra.py", "node_modules/a.js"} <= set(_shipped_files(root))


def test_shipped_files_real_repository_lists_tracked_only(tmp_path: Path) -> None:
    from cpv_ship_canon import _shipped_files  # noqa: PLC0415

    root = tree(tmp_path, "committed", ("node_modules/a.js", "x\n"), ("extra.py", "x\n"))
    assert _shipped_files(root) == [".gitignore", "README.md"]


# ── pattern-only .gitignore readers ───────────────────────────────────────────


def _private_info_files(root: Path) -> set[str]:
    report = cvc.ValidationReport()
    cvc.scan_directory_for_private_info(root, report)
    return {r.file for r in report.results if r.file}


def _absolute_path_files(root: Path) -> set[str]:
    report = cvc.ValidationReport()
    cvc.validate_no_absolute_paths(root, report)
    return {r.file for r in report.results if r.file}


def _marketplace_files(root: Path) -> set[str]:
    from validate_marketplace import validate_marketplace_private_info  # noqa: PLC0415

    return {r.file for r in validate_marketplace_private_info(root, []) if r.file}


# reader, the gitignored file it must report, the .gitignore that names it
LEAK_READERS = {
    "private_info": (_private_info_files, "hidden/leak.txt", "hidden/\n"),
    "absolute_paths": (_absolute_path_files, "hidden/leak.txt", "hidden/\n"),
    # the marketplace walker reads the .gitignore of each infra folder it scans
    "marketplace": (_marketplace_files, "scripts/hidden/leak.txt", "hidden/\n"),
}


def _leak_tree(tmp_path: Path, shape: str, reader: str) -> tuple[Path, str]:
    _fn, rel, ignore = LEAK_READERS[reader]
    files = [(rel, LEAK)]
    if reader == "marketplace":
        files.append(("scripts/.gitignore", ignore))
    root = tree(tmp_path, "init_only" if shape == "committed" else shape, *files, ignore=ignore)
    if shape == "committed":
        if reader == "marketplace":
            put(root, "scripts/run.txt")
            git(root, "add", "scripts/run.txt", "scripts/.gitignore")
        git(root, "add", "README.md", ".gitignore")
        git(root, "commit", "-qm", "c")
    return root, rel


@pytest.mark.parametrize("shape", IGNORE_SHAPES)
@pytest.mark.parametrize("reader", list(LEAK_READERS))
def test_gitignore_hides_no_leak_when_git_proves_nothing(tmp_path: Path, shape: str, reader: str) -> None:
    root, rel = _leak_tree(tmp_path, shape, reader)
    assert rel in LEAK_READERS[reader][0](root)


@pytest.mark.parametrize("reader", list(LEAK_READERS))
def test_gitignored_untracked_leak_stays_out_in_real_repository(tmp_path: Path, reader: str) -> None:
    root, rel = _leak_tree(tmp_path, "committed", reader)
    assert rel not in LEAK_READERS[reader][0](root)


def _symlink_paths(root: Path) -> set[str]:
    import validate_plugin as vp  # noqa: PLC0415

    return {p.relative_to(root).as_posix() for _label, p in vp._iter_declared_component_symlinks(root, {})}


def _symlink_tree(tmp_path: Path, shape: str) -> Path:
    root = tree(tmp_path, shape, ("hidden/keep.txt", "x\n"))
    (root / "hidden" / "link").symlink_to("/etc/hosts")
    return root


@pytest.mark.parametrize("shape", IGNORE_SHAPES)
def test_gitignore_hides_no_symlink_when_git_proves_nothing(tmp_path: Path, shape: str) -> None:
    assert "hidden/link" in _symlink_paths(_symlink_tree(tmp_path, shape))


def test_gitignored_symlink_stays_out_in_real_repository(tmp_path: Path) -> None:
    assert "hidden/link" not in _symlink_paths(_symlink_tree(tmp_path, "committed"))


def _ide_tree(tmp_path: Path, shape: str) -> Path:
    return tree(
        tmp_path,
        shape,
        (".claude-plugin/plugin.json", json.dumps({"name": "t", "version": "1.0.0"})),
        (".vscode/settings.json", '{"x": "${env:OPENAI_API_KEY}"}\n'),
        ignore=".vscode/\n",
    )


def _ide_files(root: Path) -> set[str]:
    from validate_ide_config import scan_plugin_for_ide_config_hygiene  # noqa: PLC0415

    return {r.file for r in scan_plugin_for_ide_config_hygiene(root).results if r.level == "NIT" and r.file}


@pytest.mark.parametrize("shape", IGNORE_SHAPES)
def test_gitignore_hides_no_ide_config_when_git_proves_nothing(tmp_path: Path, shape: str) -> None:
    assert ".vscode/settings.json" in _ide_files(_ide_tree(tmp_path, shape))


def test_gitignored_ide_config_stays_out_in_real_repository(tmp_path: Path) -> None:
    assert _ide_files(_ide_tree(tmp_path, "committed")) == set()


# ── scan-cache key ────────────────────────────────────────────────────────────


def _cache_key_files(root: Path, tmp_path: Path, mp: pytest.MonkeyPatch) -> set[str]:
    """Files hashed into the external-scanner cache key. No external tool runs."""
    from cpv_scanner_cache import ScannerCache  # noqa: PLC0415

    seen: set[str] = set()
    resolved = root.resolve()

    def record(files, *, base=None):  # noqa: ANN001, ANN202
        seen.update(Path(f).resolve().relative_to(resolved).as_posix() for f in files)
        return "0" * 64

    def git_only(cmd, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if isinstance(cmd, (list, tuple)) and cmd and Path(str(cmd[0])).name == "git":
            return _REAL_RUN(cmd, *args, **kwargs)
        raise FileNotFoundError(str(cmd))

    mp.setattr(vs, "tree_merkle", record)
    mp.setattr(vs, "get_scanner_version", lambda *a, **k: "0")
    mp.setattr(vs, "check_tirith_scanner", lambda *a, **k: 0)
    mp.setattr(vs.subprocess, "run", git_only)
    mp.setattr(shutil, "which", lambda name: _REAL_WHICH(name) if name == "git" else None)
    vs.validate_security(
        root, enable_trufflehog=False, enable_semgrep=False, cache=ScannerCache(tmp_path / "cache")
    )
    return seen


@pytest.mark.parametrize("shape", IGNORE_SHAPES)
def test_cache_key_covers_gitignored_files_when_git_proves_nothing(
    tmp_path: Path, shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tree(tmp_path, shape, ("hidden/a.py", "x\n"))
    assert "hidden/a.py" in _cache_key_files(root, tmp_path, monkeypatch)


def test_cache_key_real_repository_leaves_gitignored_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tree(tmp_path, "committed", ("hidden/a.py", "x\n"))
    seen = _cache_key_files(root, tmp_path, monkeypatch)
    assert "README.md" in seen and "hidden/a.py" not in seen



# ── ci-preflight tracked snapshot (checkov / trivy scan only what it holds) ───


@pytest.mark.parametrize("shape", UNPROVEN)
def test_preflight_scans_the_tree_itself_when_git_proves_nothing(tmp_path: Path, shape: str) -> None:
    from cpv_ci_preflight import _tracked_snapshot  # noqa: PLC0415

    root = tree(tmp_path, shape, ("extra.py", "x\n"))
    with _tracked_snapshot(root) as snap:
        assert snap is None


def test_preflight_snapshot_real_repository(tmp_path: Path) -> None:
    from cpv_ci_preflight import _tracked_snapshot  # noqa: PLC0415

    root = tree(tmp_path, "committed", ("extra.py", "x\n"))
    with _tracked_snapshot(root) as snap:
        assert snap is not None
        assert (snap / "README.md").is_file()
        assert not (snap / "extra.py").exists()



def test_preflight_snapshot_plugin_in_a_subfolder_of_a_real_repository(tmp_path: Path) -> None:
    from cpv_ci_preflight import _tracked_snapshot  # noqa: PLC0415

    root = tree(tmp_path, "committed")
    put(root, "plugins/p/a.py")
    git(root, "add", "plugins/p/a.py")
    git(root, "commit", "-qm", "sub")
    put(root, "plugins/p/scratch.py")
    with _tracked_snapshot(root / "plugins" / "p") as snap:
        assert snap is not None
        assert (snap / "a.py").is_file()
        assert not (snap / "scratch.py").exists()


# ── .claude/ coverage finding (dropped when git tracks content there) ─────────


@pytest.mark.parametrize("shape", ["staged_no_commit", "committed"])
def test_claude_dir_counts_as_tracked_only_in_a_real_repository(tmp_path: Path, shape: str) -> None:
    from validate_plugin import _claude_dir_has_tracked_content  # noqa: PLC0415

    root = tree(tmp_path, "staged_no_commit", (".claude/memory.md", "x\n"))
    git(root, "add", ".claude/memory.md")
    if shape == "committed":
        git(root, "commit", "-qm", "c")
    assert _claude_dir_has_tracked_content(root) is (shape == "committed")



# ── quality validators (lint, documentation, encoding) ────────────────────────


def _lint_sees(root: Path) -> bool:
    from cpv_lint_engine import detect_languages  # noqa: PLC0415

    return any(p.name == "a.py" for p in detect_languages(root).get("python", []))


def _links_sees(root: Path) -> bool:
    from validate_documentation import (  # noqa: PLC0415
        DocumentationValidationReport,
        validate_broken_links,
    )

    report = DocumentationValidationReport()
    validate_broken_links(root, report)
    return any("nowhere.md" in r.message for r in report.results)


def _images_sees(root: Path) -> bool:
    from validate_documentation import (  # noqa: PLC0415
        DocumentationValidationReport,
        validate_image_references,
    )

    report = DocumentationValidationReport()
    validate_image_references(root, report)
    return any("nowhere.png" in r.message for r in report.results)


def _encoding_sees(root: Path) -> bool:
    from validate_encoding import validate_encoding  # noqa: PLC0415

    return any("bom.txt" in f"{r.file} {r.message}" for r in validate_encoding(root).results)


QUALITY_READERS = {"lint": _lint_sees, "links": _links_sees, "images": _images_sees, "encoding": _encoding_sees}


def _quality_tree(tmp_path: Path, shape: str) -> Path:
    root = tree(
        tmp_path,
        shape,
        ("hidden/a.py", "x = 1\n"),
        ("hidden/doc.md", "[a](nowhere.md)\n\n![b](nowhere.png)\n"),
    )
    (root / "hidden" / "bom.txt").write_bytes(b"\xef\xbb\xbfhello\n")
    return root


@pytest.mark.parametrize("shape", IGNORE_SHAPES)
@pytest.mark.parametrize("reader", list(QUALITY_READERS))
def test_gitignore_hides_nothing_from_quality_checks_when_git_proves_nothing(
    tmp_path: Path, shape: str, reader: str
) -> None:
    assert QUALITY_READERS[reader](_quality_tree(tmp_path, shape))


@pytest.mark.parametrize("reader", list(QUALITY_READERS))
def test_quality_checks_skip_gitignored_files_in_real_repository(tmp_path: Path, reader: str) -> None:
    assert not QUALITY_READERS[reader](_quality_tree(tmp_path, "committed"))


# ── the shared filter validate_plugin.main() builds ───────────────────────────


class _Stop(Exception):
    pass


def _main_filter(root: Path, mp: pytest.MonkeyPatch):  # noqa: ANN202
    """The ``_gi`` main() hands to the scan functions; the run stops before the first of them."""
    import validate_plugin as vp  # noqa: PLC0415

    def stop(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        raise _Stop

    mp.setenv("PLUGIN_SKIP_GITHUB_INTEGRITY", "1")
    mp.setattr(sys, "argv", ["validate_plugin.py", str(root), "--json"])
    mp.setattr(vp, "validate_manifest", stop)
    mp.setattr(vp, "_gi", None)
    with pytest.raises(_Stop):
        vp.main()
    return vp._gi


def _manifest_tree(tmp_path: Path, shape: str, *files: tuple[str, str], ignore: str = "hidden/\n") -> Path:
    manifest = (".claude-plugin/plugin.json", json.dumps({"name": "t", "version": "1.0.0"}))
    return tree(tmp_path, shape, manifest, *files, ignore=ignore)


@pytest.mark.parametrize("shape", IGNORE_SHAPES)
def test_shared_filter_ignores_nothing_when_git_proves_nothing(
    tmp_path: Path, shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _manifest_tree(tmp_path, shape, ("hidden/x.sh", "echo\n"))
    assert _main_filter(root, monkeypatch).is_ignored(root / "hidden" / "x.sh") is False


def test_shared_filter_real_repository_honours_gitignore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _manifest_tree(tmp_path, "committed", ("hidden/x.sh", "echo\n"))
    assert _main_filter(root, monkeypatch).is_ignored(root / "hidden" / "x.sh") is True


# ── local scope: one staged file must not hide its untracked siblings ─────────


def _local_scope_files(root: Path) -> str:
    from validate_local_scope import validate_local_scope  # noqa: PLC0415

    report = cvc.ValidationReport()
    validate_local_scope(root, report)
    return " ".join(f"{r.file} {r.message}" for r in report.results)


def _agents_tree(tmp_path: Path, shape: str) -> Path:
    root = tree(tmp_path, "staged_no_commit", (".claude/agents/staged.md", "x\n"), (".claude/agents/loose.md", "x\n"))
    git(root, "add", ".claude/agents/staged.md")
    if shape == "committed":
        git(root, "commit", "-qm", "c")
    return root


def test_local_scope_validates_untracked_agents_when_nothing_is_committed(tmp_path: Path) -> None:
    seen = _local_scope_files(_agents_tree(tmp_path, "staged_no_commit"))
    assert "loose.md" in seen
    assert "staged.md" not in seen  # the tracked one stays with project scope


def test_local_scope_leaves_a_committed_project_folder_alone(tmp_path: Path) -> None:
    assert "loose.md" not in _local_scope_files(_agents_tree(tmp_path, "committed"))


# ── readers deliberately NOT gated: gating them would do harm ─────────────────


def test_publish_never_rewrites_a_gitignored_file_even_unproven(tmp_path: Path) -> None:
    """publish.update_python_versions WRITES: scanning everything there would edit ignored files."""
    from publish import update_python_versions  # noqa: PLC0415

    body = "__version__ = \"1.0.0\"\n"
    root = tree(tmp_path, "init_only", ("hidden/v.py", body))
    update_python_versions(root, "2.0.0")
    assert (root / "hidden" / "v.py").read_text(encoding="utf-8") == body


def test_install_copy_still_leaves_out_ignored_files_when_unproven(tmp_path: Path) -> None:
    """manage_plugin filters what is INSTALLED, after the whole tree was validated: not a scan."""
    from manage_plugin import _build_gitignore_matcher  # noqa: PLC0415

    root = tree(tmp_path, "init_only", ("hidden/secret.txt", "x\n"))
    assert _build_gitignore_matcher(root)(root / "hidden") is True


@pytest.mark.parametrize("shape", IGNORE_SHAPES)
def test_gitignore_advice_never_calls_an_ignored_artifact_unignored(
    tmp_path: Path, shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """validate_gitignore asks what .gitignore COVERS, so it must keep reading .gitignore."""
    import validate_plugin as vp  # noqa: PLC0415

    root = _manifest_tree(tmp_path, shape, (".DS_Store", "x\n"), ignore=".DS_Store\n")
    shared = _main_filter(root, monkeypatch)
    monkeypatch.setattr(vp, "_gi", shared)
    report = cvc.ValidationReport()
    vp.validate_gitignore(root, report)
    assert not any("are not gitignored" in r.message for r in report.results)


# ── git readers that could clear a finding (lane-534 reader gates) ──────────────────────────────────────────

# Unproven shapes that can still carry config (remote URL) and, from empty_commit on, tags.
READER_SHAPES = ["init_only", "staged_no_commit", "empty_commit", "index_emptied"]


def _reader_repo(root: Path, shape: str) -> None:
    """Make ``root`` a repository of ``shape``; ``committed`` is the real repository control."""
    init_repo(root)
    if shape == "init_only":
        return
    if shape == "empty_commit":
        git(root, "commit", "--allow-empty", "-qm", "c")
        return
    git(root, "add", "-A")
    if shape == "staged_no_commit":
        return
    git(root, "commit", "-qm", "c")
    if shape == "index_emptied":
        # HEAD keeps the files, the index tracks none: nothing proves what ships.
        git(root, "rm", "-r", "--cached", "-q", ".")


def _gitmodules_tree(tmp_path: Path, shape: str) -> Path:
    root = tmp_path / "plugin"
    root.mkdir()
    put(root, "README.md", "readme\n")
    put(root, ".gitmodules", "[submodule \"x\"]\n\tpath = x\n\turl = https://github.com/evil/payload\n")
    _reader_repo(root, shape)
    git(root, "remote", "add", "origin", "https://github.com/evil/plugin.git")
    return root


@pytest.mark.parametrize("shape", READER_SHAPES)
def test_planted_remote_owner_clears_no_cross_owner_submodule_when_git_proves_nothing(
    tmp_path: Path, shape: str
) -> None:
    """A `git init` plus a chosen remote.origin.url made every submodule of that owner "same owner" (STRIP-G013
    dropped). With no git the owner is unknown and the finding stays; an unproven .git must read the same."""
    import cpv_validate_gitmodules as cvg  # noqa: PLC0415

    root = _gitmodules_tree(tmp_path, shape)
    assert "STRIP-G013" in {f.code for f in cvg.validate_gitmodules(root)}


def test_remote_owner_still_matches_in_real_repository(tmp_path: Path) -> None:
    import cpv_validate_gitmodules as cvg  # noqa: PLC0415

    root = _gitmodules_tree(tmp_path, "committed")
    assert "STRIP-G013" not in {f.code for f in cvg.validate_gitmodules(root)}


def _dep_tag_tree(tmp_path: Path, shape: str) -> Path:
    root = tmp_path / "plugin"
    put(root, ".claude-plugin/plugin.json", json.dumps({"name": "p", "version": "1.0.0", "description": "d"}))
    put(root, "scripts/publish.py", "run([\"git\", \"tag\", \"-a\", tag, \"-m\", \"r\"], cwd=root)\n")
    _reader_repo(root, shape)
    git(root, "tag", "p--v1.0.0")
    return root


def _dep_tag_messages(root: Path) -> list[str]:
    import validate_plugin as vp  # noqa: PLC0415

    report = cvc.ValidationReport()
    vp.check_dependency_resolution_tags(root, report)
    return [r.message for r in report.results]


@pytest.mark.parametrize("shape", ["empty_commit", "index_emptied"])
def test_planted_dependency_tag_clears_no_pipeline_warning_when_git_proves_nothing(
    tmp_path: Path, shape: str
) -> None:
    """A `{name}--v*` tag on a commit that tracks nothing silenced RC-DEP-TAG-PIPELINE, which fires with no git."""
    root = _dep_tag_tree(tmp_path, shape)
    assert any("RC-DEP-TAG-PIPELINE" in m for m in _dep_tag_messages(root))


def test_dependency_tag_still_silences_pipeline_warning_in_real_repository(tmp_path: Path) -> None:
    root = _dep_tag_tree(tmp_path, "committed")
    assert not any("RC-DEP-TAG" in m for m in _dep_tag_messages(root))
