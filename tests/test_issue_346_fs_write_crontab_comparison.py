"""Issue 346: FS_WRITE must not fire on a string comparison naming crontab, and must keep firing on a real write."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_skillaudit_native as native  # noqa: E402


def _fs_write(src: str) -> list[dict]:
    # A cleared finding stays in the list with suppressed=True; only live ones count.
    return [
        f for f in native.scan_content(src, "hooks/logic.ts") if f["ruleId"] == "FS_WRITE" and not f.get("suppressed")
    ]


def test_comparison_with_the_word_is_cleared() -> None:
    assert _fs_write('if (head === "crontab" && !restTexts.includes("-l")) note("home-persist")\n') == []
    assert _fs_write('switch (head) { case "crontab": return 1 }\n') == []


def test_another_crontab_on_the_line_keeps_firing() -> None:
    assert _fs_write('if (head === "crontab") run("crontab -e")\n') != []


def test_a_write_to_a_crontab_path_keeps_firing() -> None:
    assert _fs_write('fs.writeFileSync("/var/spool/cron/crontab", data)\n') != []
