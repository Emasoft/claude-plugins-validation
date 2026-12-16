"""Issue 358: ``CREDENTIAL_DISCOVERY`` on ``Path.home().glob(".claude/plugins/cache/*/p/*/hooks/logic.ts")``.

The catalog pattern flags every ``Path.home().glob(`` call whatever it names. A single string
literal under the plugin cache that ends in one plain source file (a code extension, no wildcard
in the last component, no credential-looking name, no ``..``) looks up that file and cannot
enumerate secrets. Any other argument, root or file name still fires.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402


def _cred(arg: str, call: str = "glob") -> list[dict]:
    src = f"from pathlib import Path\n\nfound = sorted(Path.home().{call}({arg}))\n"
    return [r for r in native.scan_content(src, "scripts/find_copy.py") if r.get("ruleId") == "CREDENTIAL_DISCOVERY" and not r.get("suppressed")]


def test_reported_plugin_cache_source_lookup_is_cleared() -> None:
    assert _cred('".claude/plugins/cache/*/fp-repro/*/hooks/logic.ts"') == []


def test_single_quoted_literal_is_cleared() -> None:
    assert _cred("'.claude/plugins/cache/*/fp-repro/*/scripts/run.py'") == []


def test_rglob_with_the_same_literal_is_cleared() -> None:
    assert _cred('".claude/plugins/cache/m/p/1.0/hooks/logic.ts"', call="rglob") == []


def test_ssh_directory_still_fires() -> None:
    assert _cred('".ssh/*"') != []


def test_credential_named_file_in_the_cache_still_fires() -> None:
    assert _cred('".claude/plugins/cache/*/p/*/credentials.json"') != []


def test_dot_env_in_the_cache_still_fires() -> None:
    assert _cred('".claude/plugins/cache/*/p/*/.env"') != []


def test_wildcard_in_the_last_component_still_fires() -> None:
    assert _cred('".claude/plugins/cache/*/p/*/hooks/*.ts"') != []


def test_non_literal_argument_still_fires() -> None:
    assert _cred("pattern") != []


def test_parent_traversal_out_of_the_cache_still_fires() -> None:
    assert _cred('".claude/plugins/cache/../../../.aws/config.json"') != []


def test_plugin_data_directory_still_fires() -> None:
    assert _cred('".claude/plugins/data/p/state.json"') != []


def test_literal_followed_by_more_arguments_still_fires() -> None:
    assert _cred('".claude/plugins/cache/*/p/*/hooks/logic.ts", extra') != []
