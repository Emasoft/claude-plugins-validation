"""TRDD-0XYAXADY lane-534 fix2 (holds report item 4, Bandit B613): no raw invisible or bidi character in the native source.

The invisible-character table and the detector loop are written with named escapes, so a reviewer sees what each
literal is and Bandit B613 (bidirectional control characters in source) has nothing to report. The table values
must stay the same code points. Expected values are built from integers, never written raw.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402

NATIVE_SOURCE = SCRIPTS / "cpv_skillaudit_native.py"

EXPECTED_TABLE = [
    (0x200B, "Zero-width space"),
    (0x200C, "Zero-width non-joiner"),
    (0x200D, "Zero-width joiner"),
    (0x2060, "Word joiner"),
    (0x2061, "Function application"),
    (0x2062, "Invisible times"),
    (0x2063, "Invisible separator"),
    (0x2064, "Invisible plus"),
    (0xFEFF, "Zero-width no-break space (BOM)"),
    (0x00AD, "Soft hyphen"),
    (0x034F, "Combining grapheme joiner"),
    (0x061C, "Arabic letter mark"),
    (0x180E, "Mongolian vowel separator"),
    (0x2028, "Line separator"),
    (0x2029, "Paragraph separator"),
    (0x202A, "LTR embedding"),
    (0x202B, "RTL embedding"),
    (0x202C, "Pop directional"),
    (0x202D, "LTR override"),
    (0x202E, "RTL override"),
]

# U+200B-U+200F, U+2028-U+202E, U+2060-U+2064, U+FEFF, U+00AD, plus the other table members, plus the bidi
# isolates U+2066-U+2069 (also bidi controls for Bandit B613, though not in the table).
FORBIDDEN_RAW = frozenset(
    [*range(0x200B, 0x2010), *range(0x2028, 0x202F), *range(0x2060, 0x206A), 0xFEFF, 0x00AD, 0x034F, 0x061C, 0x180E]
)


def test_invisible_chars_table_code_points_unchanged() -> None:
    got = [(ord(ch), name) for ch, name in native._INVISIBLE_CHARS]
    assert all(len(ch) == 1 for ch, _ in native._INVISIBLE_CHARS)
    assert got == EXPECTED_TABLE


def _raw_hits(path: Path) -> list[tuple[int, int, str]]:
    # Split on "\n" only: str.splitlines() would treat U+2028/U+2029 as line breaks and shift the numbers.
    text = path.read_bytes().decode("utf-8")
    hits = []
    for lineno, line in enumerate(text.split("\n"), start=1):
        for col, ch in enumerate(line, start=1):
            if ord(ch) in FORBIDDEN_RAW:
                hits.append((lineno, col, f"U+{ord(ch):04X}"))
    return hits


@pytest.mark.parametrize(
    "path",
    [NATIVE_SOURCE, Path(__file__).resolve(), ROOT / "tests" / "test_lane534_g3_stricter_bom.py"],
    ids=lambda p: p.name,
)
def test_source_has_no_raw_invisible_characters(path: Path) -> None:
    assert _raw_hits(path) == []
