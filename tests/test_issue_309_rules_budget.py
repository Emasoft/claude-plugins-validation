"""Issue 309: the rules budget reports the rules/ subfolder split as INFO and still counts every file.

A rules/ subfolder over budget must still produce the budget WARNING (control).
"""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from validate_rules import validate_rules_directory


def _write_rules(tmp_path: Path) -> Path:
    rules_dir = tmp_path / "rules"
    (rules_dir / "references").mkdir(parents=True)
    (rules_dir / "top.md").write_text("# Top rule\n\nShort loaded rule.\n", encoding="utf-8")
    big_text = "lorem ipsum dolor sit amet " * 2300
    (rules_dir / "references" / "big.md").write_text(big_text, encoding="utf-8")
    return rules_dir


class TestRulesSubfolderSplit:
    def test_subfolder_split_is_reported_as_info(self, tmp_path, monkeypatch):
        """The report carries an INFO line with the top-level vs rules/ subfolder token split."""
        monkeypatch.setenv("CPV_RULES_PARALLEL", "0")
        report = validate_rules_directory(_write_rules(tmp_path))
        infos = [r.message for r in report.results if r.level == "INFO"]
        assert any("top-level" in m and "subfolders" in m for m in infos), infos

    def test_over_budget_subfolder_still_warns(self, tmp_path, monkeypatch):
        """Control: an over-budget rules/ subfolder is still counted, so the budget WARNING still fires."""
        monkeypatch.setenv("CPV_RULES_PARALLEL", "0")
        report = validate_rules_directory(_write_rules(tmp_path))
        warnings = [r.message for r in report.results if r.level == "WARNING"]
        assert any("exceeds" in m for m in warnings), warnings
