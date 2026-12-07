"""Issue 318 items 3 and 4a: the canon must use the REPOSITORY name where it means the
repository, and `standardize --fix` must not create the optional component folders.

Defect A: cliff.toml and notify-marketplace.yml were rendered with the PLUGIN name as
the repository name, wrong whenever the two differ (a mod named `my-mod` living in the
repository `other-repo`). The owner/repo now come from the manifest `repository` (or
`homepage`) through ONE strict parser; whatever it returns is written into generated
YAML, TOML and shell text, so anything that is not a plain GitHub name is rejected.

Defect B: agents/, commands/ and skills/ are optional components; `--fix` must neither
audit them as missing nor create them empty.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

NOTIFY = ".github/workflows/notify-marketplace.yml"
CLIFF = "cliff.toml"


def _parse(manifest: dict) -> tuple[str, str]:
    # Imported here so a missing parser fails each test, not the whole collection.
    from standardize_plugin import _parse_github_repo

    return _parse_github_repo(manifest)


def _manifest(repository: object = "https://github.com/acme/other-repo", **extra: object) -> dict:
    m: dict = {
        "name": "my-mod",
        "version": "0.1.0",
        "description": "d",
        "author": {"name": "T", "email": "t@example.com"},
    }
    if repository is not None:
        m["repository"] = repository
    m.update(extra)
    return m


# --------------------------------------------------------------------------- parser

ACCEPTED = [
    "https://github.com/acme/other-repo",
    "https://github.com/acme/other-repo.git",
    "https://github.com/acme/other-repo/",
    "https://github.com/acme/other-repo.git/",
    "https://github.com/acme/other-repo?tab=readme",
    "https://github.com/acme/other-repo#readme",
    "https://github.com/acme/other-repo/tree/main/sub/dir",
    "https://github.com/acme/other-repo/tree/main?x=$(id)",
    "git+https://github.com/acme/other-repo.git",
    "ssh://git@github.com/acme/other-repo.git",
    "git+ssh://git@github.com/acme/other-repo.git",
    "git://github.com/acme/other-repo.git",
    "git@github.com:acme/other-repo.git",
    "git@github.com:acme/other-repo",
    "HTTPS://GitHub.COM/acme/other-repo",
    "  https://github.com/acme/other-repo  ",
    # old _guess_github_owner accepted these; only the validated names are used
    "http://github.com/acme/other-repo",
    "https://www.github.com/acme/other-repo",
    "github.com/acme/other-repo",
    "www.github.com/acme/other-repo.git",
]


@pytest.mark.parametrize("url", ACCEPTED)
def test_accepted_url_forms(url: str) -> None:
    assert _parse(_manifest(url)) == ("acme", "other-repo")


def test_dict_repository_with_url() -> None:
    assert _parse(_manifest({"type": "git", "url": "git+https://github.com/acme/other-repo.git"})) == (
        "acme",
        "other-repo",
    )


def test_case_and_punctuation_in_names_are_preserved() -> None:
    assert _parse(_manifest("https://github.com/Acme-Co/My.Repo_x-1.git")) == ("Acme-Co", "My.Repo_x-1")


def test_homepage_is_used_only_when_repository_is_absent_or_empty() -> None:
    home = "https://github.com/acme/other-repo"
    assert _parse(_manifest(None, homepage=home)) == ("acme", "other-repo")
    assert _parse(_manifest("", homepage=home)) == ("acme", "other-repo")
    # A repository that is set but not on GitHub is not overridden by the homepage.
    assert _parse(_manifest("https://gitlab.com/acme/other-repo", homepage=home)) == ("", "")


REJECTED = [
    # host must be exactly github.com
    "https://github.com.evil.example/acme/other-repo",
    "https://evil.example/github.com/acme/other-repo",
    "https://evil.example/acme/github.com",
    "https://notgithub.com/acme/other-repo",
    "https://github.com@evil.example/acme/other-repo",
    "https://user@github.com/acme/other-repo",
    "https://github.com:8080/acme/other-repo",
    "https://gitlab.com/acme/other-repo",
    "ssh://evil@github.com/acme/other-repo.git",
    "git@github.com.evil.example:acme/other-repo.git",
    "evilgithub.com/acme/other-repo",
    "x.github.com/acme/other-repo",
    "www.github.com.evil.example/acme/other-repo",
    "https://www.github.com.evil.example/acme/other-repo",
    "http://github.com@evil.example/acme/other-repo",
    "acme/other-repo",
    # shape
    "https://github.com/acme",
    "https://github.com/",
    "https://github.com/acme/other-repo/issues",
    "https://github.com/acme/other-repo/extra/segments",
    "https://github.com/acme/.git",
    "https://github.com/acme/..",
    "https://github.com/acme/.",
    # owner: only [A-Za-z0-9-]
    "https://github.com/ac$(id)me/other-repo",
    "https://github.com/ac;me/other-repo",
    "https://github.com/ac me/other-repo",
    "https://github.com/ac\"me/other-repo",
    "https://github.com/ac_me/other-repo",
    "https://github.com/ac.me/other-repo",
    "https://github.com/ac{{me}}/other-repo",
    "https://github.com/ac`id`me/other-repo",
    "https://github.com/ac\nme/other-repo",
    # repo: only [A-Za-z0-9._-]
    "https://github.com/acme/repo$(id)",
    "https://github.com/acme/repo;rm",
    "https://github.com/acme/re po",
    "https://github.com/acme/re\"po",
    "https://github.com/acme/re{{po}}",
    "https://github.com/acme/re`id`po",
    "https://github.com/acme/re\npo",
    "https://github.com/acme/re:po",
    "git@github.com:acme/repo;x.git",
    "https://github.com/acme/other-repo\nname: injected",
]


@pytest.mark.parametrize("url", REJECTED)
def test_rejected_urls_give_empty_pair(url: str) -> None:
    assert _parse(_manifest(url)) == ("", "")


@pytest.mark.parametrize("value", [None, "", 5, ["https://github.com/acme/other-repo"], {}, {"url": 5}, {"type": "git"}])
def test_non_url_values_give_empty_pair(value: object) -> None:
    assert _parse(_manifest(value)) == ("", "")


def test_guess_github_owner_uses_the_parser() -> None:
    from standardize_plugin import _guess_github_owner

    assert _guess_github_owner(_manifest({"url": "git@github.com:acme/other-repo.git"})) == "acme"
    assert _guess_github_owner(_manifest("https://github.com.evil.example/acme/x")) == ""
    assert _guess_github_owner(_manifest(None)) == ""


def test_params_from_manifest_carries_owner_and_repo() -> None:
    from standardize_plugin import _params_from_manifest

    p = _params_from_manifest(_manifest())
    assert (p.name, p.github_owner, p.github_repo, p.repo_name) == ("my-mod", "acme", "other-repo", "other-repo")
    q = _params_from_manifest(_manifest(None))
    assert (q.github_owner, q.github_repo, q.repo_name) == ("", "", "my-mod")


# --------------------------------------------------------------------------- PluginParams


def _params(**kw: object):
    from generate_plugin_repo import PluginParams

    base: dict = {
        "name": "my-mod",
        "description": "d",
        "author": "T",
        "author_email": "t@example.com",
        "github_owner": "acme",
        "marketplace": "acme-market",
    }
    base.update(kw)
    return PluginParams(**base)


def test_repo_name_prefers_github_repo_and_falls_back_to_name() -> None:
    assert _params(github_repo="other-repo").repo_name == "other-repo"
    assert _params().repo_name == "my-mod"
    assert _params(github_repo="other-repo").github_url == "https://github.com/acme/other-repo"


# --------------------------------------------------------------------------- generators


def test_cliff_toml_uses_the_repository_name() -> None:
    from generate_plugin_repo import gen_cliff_toml

    out = gen_cliff_toml(_params(github_repo="other-repo"))
    assert "https://github.com/acme/other-repo/issues/" in out
    assert "acme/my-mod" not in out


def test_notify_marketplace_uses_the_plugin_repository_for_the_secret() -> None:
    from generate_plugin_repo import gen_notify_marketplace_yml

    out = gen_notify_marketplace_yml(_params(github_repo="other-repo", marketplace_owner="mkt-owner"))
    # The secret lives in the PLUGIN repository, so owner/repo are the plugin ones, not the marketplace owner.
    assert "gh secret set MARKETPLACE_PAT --repo acme/other-repo" in out
    assert "acme/my-mod" not in out
    assert "mkt-owner/other-repo" not in out
    assert "mkt-owner/my-mod" not in out
    # The marketplace target itself is unchanged.
    assert "MARKETPLACE_OWNER: \x27mkt-owner\x27" in out


def test_no_repository_falls_back_to_the_name_as_before() -> None:
    from generate_plugin_repo import gen_cliff_toml, gen_notify_marketplace_yml

    p = _params()
    assert "https://github.com/acme/my-mod/issues/" in gen_cliff_toml(p)
    assert "gh secret set MARKETPLACE_PAT --repo acme/my-mod" in gen_notify_marketplace_yml(p)


def test_no_rendered_file_names_the_repository_after_the_plugin() -> None:
    """Render the whole scaffold: no file may build a github URL / owner/repo pair from the plugin name."""
    from generate_plugin_repo import generate_all_files

    with_repo = {rel: c for rel, c, _x in generate_all_files(_params(github_repo="other-repo"))}
    without = {rel: c for rel, c, _x in generate_all_files(_params())}
    for rel, content in with_repo.items():
        assert "github.com/acme/my-mod" not in content, rel
        assert "acme/my-mod" not in content, rel
    # Control: without a repository name the plugin name is (as before) the repository name,
    # so the assertion above can fail.
    assert any("acme/my-mod" in c for c in without.values())
    # The release machinery text does not depend on the repository name.
    for rel in ("scripts/publish.py", "git-hooks/pre-push"):
        assert with_repo[rel] == without[rel], rel
    changed = {rel for rel in with_repo if with_repo[rel] != without[rel]}
    assert {CLIFF, NOTIFY} <= changed


# --------------------------------------------------------------------------- drift agreement


def _plugin(tmp_path: Path, *, render_with_repo: bool) -> Path:
    from generate_plugin_repo import gen_cliff_toml, gen_notify_marketplace_yml
    from standardize_plugin import _params_from_manifest

    root = tmp_path / "my-mod"
    (root / ".claude-plugin").mkdir(parents=True)
    manifest = _manifest()
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest))
    params = _params_from_manifest(manifest)
    if not render_with_repo:
        params.github_repo = ""
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / NOTIFY).write_text(gen_notify_marketplace_yml(params))
    (root / CLIFF).write_text(gen_cliff_toml(params))
    return root


def _drift(root: Path, rel: str) -> list[str]:
    from cpv_validation_common import ValidationReport
    from validate_plugin import validate_canonical_pipeline_drift

    report = ValidationReport()
    validate_canonical_pipeline_drift(root, report)
    return [r.message for r in report.results if "RC-PIPELINE-DRIFT-001" in r.message and rel in r.message]


@pytest.mark.parametrize("rel", [NOTIFY, CLIFF])
def test_correctly_rendered_file_is_not_drift(tmp_path: Path, rel: str) -> None:
    root = _plugin(tmp_path, render_with_repo=True)
    assert "acme/other-repo" in (root / rel).read_text()
    assert _drift(root, rel) == []


@pytest.mark.parametrize("rel", [NOTIFY, CLIFF])
def test_file_rendered_with_the_plugin_name_as_repo_is_drift(tmp_path: Path, rel: str) -> None:
    root = _plugin(tmp_path, render_with_repo=False)
    assert "acme/my-mod" in (root / rel).read_text()
    assert len(_drift(root, rel)) == 1


# --------------------------------------------------------------------------- Defect B


def _bare_plugin(tmp_path: Path, **dirs: bool) -> Path:
    root = tmp_path / "bare"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(_manifest()))
    for name, present in dirs.items():
        if present:
            (root / name).mkdir()
    return root


def test_component_dirs_exclude_the_optional_components() -> None:
    import standardize_plugin

    for name in ("agents", "commands", "skills"):
        assert name not in standardize_plugin.COMPONENT_DIRS
    for name in (".claude-plugin", ".github/workflows", "git-hooks", "hooks", "scripts", "tests"):
        assert name in standardize_plugin.COMPONENT_DIRS


def test_audit_does_not_report_optional_dirs(tmp_path: Path) -> None:
    from standardize_plugin import audit_component_dirs

    names = {i.name for i in audit_component_dirs(_bare_plugin(tmp_path))}
    assert not names & {"agents", "commands", "skills"}


def test_fix_creates_no_optional_component_folders(tmp_path: Path) -> None:
    from standardize_plugin import AuditItem, audit_component_dirs, fix_missing_files

    root = _bare_plugin(tmp_path)
    # A missing generator-backed file is needed to enter the file/dir fix branch.
    results = [AuditItem("files", CLIFF, "MISSING", "cliff missing"), *audit_component_dirs(root)]
    fix_missing_files(root, results, dry_run=False)
    assert (root / CLIFF).is_file()
    for name in ("agents", "commands", "skills"):
        assert not (root / name).exists(), name
    # The required ones are still provisioned.
    for name in ("scripts", "tests", "hooks", "git-hooks"):
        assert (root / name).is_dir(), name


def test_an_existing_optional_dir_is_left_alone(tmp_path: Path) -> None:
    from standardize_plugin import AuditItem, audit_component_dirs, fix_missing_files

    root = _bare_plugin(tmp_path, skills=True)
    (root / "skills" / "keep.txt").write_text("x")
    results = [AuditItem("files", CLIFF, "MISSING", "cliff missing"), *audit_component_dirs(root)]
    fix_missing_files(root, results, dry_run=False)
    assert (root / "skills" / "keep.txt").read_text() == "x"
