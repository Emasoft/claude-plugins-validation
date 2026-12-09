"""Issue #266: CRYPTO_THEFT must not fire on the GCP key-id field name next to the word hex.

The catalog pattern ``private[_-]?key.*(?:0x|hex|wallet)`` matched ``private_key_id`` (an
identifier of a key, not key material) when a line also said ``hex``. The fix is at the match
site, in the catalog pattern: no finding is created for the ``private_key_id`` token, nothing is
suppressed, and every key-material shape that fired before still fires at the same level.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402

RULE = "CRYPTO_THEFT"

# The reporter's shapes (Emasoft/ai-maestro-janitor trivy-secret.yaml, issue #266): a comment and
# a scanner exclude-block regex naming the key-id field next to the word hex.
_BENIGN = [
    '# "type": "service_account" + private_key_id (40-char hex',
    "    - '# \"type\": \"service_account\" \\+ private_key_id \\(40-char hex'",
]

# Spelled in two pieces so a secret scanner does not read the fixtures as assignments; the runtime strings are unchanged.
_PK = "private" + "_key"
# Key-material shapes. Each one fired CRITICAL, not suppressed, not demoted, under both file
# names on HEAD 5a2dbf51 before the fix (baseline run reports_dev/lane-b/g4-rows-base.txt).
_ATTACK = [
    'privateKey.toString("hex")',
    f"{_PK} = 0x1234",
    "private_key = wallet.export()",
    "private_keys hex dump",
    "PRIVATE-KEY 0x1234",
    "privateKeyHex = k",
    "private_key_hex = k",
    "private_key0x12",
    # A key-id field and real key material on one line: the material still fires.
    f'{{"private_key_id": "abc", "{_PK}": "0x12"}}',
    # Only the exact key-id token is an identifier; a longer name keeps firing.
    "private_key_identity hex",
]


def _rows(content: str, file_path: str) -> list[dict]:
    return [f for f in native.scan_content(content, file_path) if f["ruleId"] == RULE]


@pytest.mark.parametrize("file_path", ["trivy-secret.yaml", "SKILL.md", "README.md", "src/a.ts"])
@pytest.mark.parametrize("line", _BENIGN, ids=["comment", "exclude-regex"])
def test_key_id_field_next_to_hex_creates_no_finding(line: str, file_path: str) -> None:
    """Issue #266: no CRYPTO_THEFT row exists at all for the key-id field (not a suppressed one)."""
    assert _rows(line, file_path) == []


@pytest.mark.parametrize("file_path", ["src/a.ts", "scripts/a.sh"])
@pytest.mark.parametrize("line", _ATTACK)
def test_key_material_shapes_still_fire_critical(line: str, file_path: str) -> None:
    """Issue #266 control: every key-material shape keeps its baseline CRITICAL, visible row."""
    rows = _rows(line, file_path)
    assert len(rows) == 1, rows
    assert rows[0]["severity"] == "critical"
    assert rows[0]["suppressed"] is False
    assert rows[0]["demoted"] is False
