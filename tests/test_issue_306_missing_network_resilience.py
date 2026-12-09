#!/usr/bin/env python3
"""Issue #306: publish.py imports cpv_network_resilience but the module is absent; nothing reported it.

The canon publish.py imports gh_with_retry / git_with_retry with an ImportError
fallback to plain subprocess shims (no retry), so a missing helper degrades every
release silently. The fix: MAJOR [RC-PUBLISH-NETWORK-HELPER-001] when scripts/publish.py
has a non-comment import of cpv_network_resilience and scripts/cpv_network_resilience.py
is absent, on every profile except remote-validation (triage decision 6, confirmed by the
main agent: that canon does not ship the helper and its own canon publish.py imports it
inside try/except ImportError, so the missing helper is benign by design there).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-PUBLISH-NETWORK-HELPER-001]"
IMPORT = "try:\n    from cpv_network_resilience import (\n        gh_with_retry,\n        git_with_retry,\n    )\nexcept ImportError:\n    pass\n"


def _plugin(tmp_path: Path, publish: str | None, helper: bool, profile: str | None = None) -> Path:
    root = tmp_path / "plug"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "scripts").mkdir()
    manifest: dict[str, object] = {"name": "plug", "version": "1.0.0", "description": "d", "author": {"name": "a"}}
    if profile is not None:
        manifest["cpv"] = {"pipeline_profile": profile}
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    if publish is not None:
        (root / "scripts" / "publish.py").write_text(publish, encoding="utf-8")
    if helper:
        (root / "scripts" / "cpv_network_resilience.py").write_text("def gh_with_retry(c):\n    pass\n", encoding="utf-8")
    return root


def _rows(root: Path) -> list[tuple[str, str]]:
    report = ValidationReport()
    vp.validate_canonical_pipeline_drift(root, report)
    return [(str(r.level), r.message) for r in report.results if RULE in r.message]


def test_import_without_helper_is_major(tmp_path: Path) -> None:
    rows = _rows(_plugin(tmp_path, IMPORT, helper=False))
    assert len(rows) == 1
    assert "MAJOR" in rows[0][0]


def test_import_with_helper_is_clean(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, IMPORT, helper=True)) == []


def test_plain_import_form_without_helper_is_major(tmp_path: Path) -> None:
    assert len(_rows(_plugin(tmp_path, "import cpv_network_resilience\n", helper=False))) == 1


def test_commented_import_is_clean(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, "# from cpv_network_resilience import gh_with_retry\n", helper=False)) == []


def test_publish_without_import_is_clean(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, "import subprocess\n", helper=False)) == []


def test_remote_validation_profile_with_guarded_import_is_clean(tmp_path: Path) -> None:
    """Decision 6 (final, main agent): the remote-validation canon does not ship the helper
    and its own canon publish.py imports it inside try/except ImportError with fallback
    shims, so the missing helper is benign by design there and is not flagged."""
    assert _rows(_plugin(tmp_path, IMPORT, helper=False, profile="remote-validation")) == []
def test_remote_validation_profile_without_import_is_clean(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, "import subprocess\n", helper=False, profile="remote-validation")) == []


# The #306 reporter shape (reports-sanitizer 0.3.1 scripts/publish.py:120-140): the import
# carries a trailing pyright comment, inside try/except ImportError with fallback shims.
REPORTER_SHAPE = (
    "import subprocess\nimport sys\n\ntry:\n"
    "    # the typed real import and the ImportError fallback shims below\n"
    "    from cpv_network_resilience import gh_with_retry, git_with_retry  # pyright: ignore[reportAssignmentType]\n"
    "except ImportError:\n"
    "    # Fallback: scripts/cpv_network_resilience.py was not shipped with this\n"
    "    print(\"[publish.py] WARNING: scripts/cpv_network_resilience.py missing\", file=sys.stderr)\n\n"
    "    def gh_with_retry(cmd, **kwargs):  # type: ignore[no-redef, misc]\n"
    "        return subprocess.run(cmd, timeout=600, **kwargs)\n"
)


def test_reporter_shape_remote_validation_stays_clean(tmp_path: Path) -> None:
    """Decision 6 (final): on remote-validation the guarded import is benign by design."""
    assert _rows(_plugin(tmp_path, REPORTER_SHAPE, helper=False, profile="remote-validation")) == []


def test_reporter_shape_standard_profile_fires_restore_message(tmp_path: Path) -> None:
    rows = _rows(_plugin(tmp_path, REPORTER_SHAPE, helper=False))
    assert len(rows) == 1 and "Restore the helper" in rows[0][1]


def test_other_non_standard_profile_still_flagged(tmp_path: Path) -> None:
    assert len(_rows(_plugin(tmp_path, IMPORT, helper=False, profile="submodule-build"))) == 1



def test_canon_publish_of_every_profile_has_no_row(tmp_path: Path) -> None:
    """The real gen_publish_py output of all 4 profiles: zero RC-PUBLISH-NETWORK-HELPER-001
    rows. The vendored profiles ship the helper (canon); remote-validation does not."""
    import generate_plugin_repo as gen
    from standardize_plugin import _params_from_manifest

    params = _params_from_manifest({"name": "plug", "version": "1.0.0", "description": "d", "author": {"name": "a"}})
    for profile in ("standard", "remote-validation", "submodule-build", "binary-release"):
        sub = tmp_path / profile
        sub.mkdir()
        canon = gen.gen_publish_py(params, profile)
        assert vp._NETWORK_RESILIENCE_IMPORT_RE.search(canon), profile
        root = _plugin(sub, canon, helper=profile != "remote-validation", profile=profile)
        assert _rows(root) == [], profile
