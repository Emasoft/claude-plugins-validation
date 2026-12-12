"""Lane C review C7 (TRDD-CXMOFQ7L): the escape check must run before the template/example skip.

`_is_template_or_example_path` skipped a markdown link before `_target_escapes` saw it, so a
link that resolves OUTSIDE the plugin root got no row when it also looked like an example:
`../other/...`, `../example/...`, `~/...`, or a `foo` basename. Inputs from
reports_dev/lane-c/review/probe_cxm.py (each from agents/router.md, each climbing out).
Controls: template / example links that stay inside the plugin stay silent, and no host
path appears in any message.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import cpv_validation_common as c  # noqa: E402

# The skip set validate_plugin.validate_md_content_references passes (production caller).
SKIP_PATTERNS = {"node_modules/", "__pycache__/", ".git/", "<placeholder", "${", "$("}


def _rows(tmp_path: Path, body: str) -> list[tuple[str, str]]:
    plugin = tmp_path / "plugin"
    (plugin / "agents").mkdir(parents=True, exist_ok=True)
    (tmp_path / "outside.txt").write_text("host\n", encoding="utf-8")
    (tmp_path / "foo.txt").write_text("host\n", encoding="utf-8")
    md = plugin / "agents" / "router.md"
    md.write_text("# r\n" + body, encoding="utf-8")
    report = c.ValidationReport()
    c.validate_md_file_paths(md_file=md, plugin_root=plugin, report=report, skip_patterns=set(SKIP_PATTERNS))
    assert not any(str(tmp_path) in r.message for r in report.results), "host path leaked"
    return [(r.level, r.message) for r in report.results if r.level != "INFO" and r.level != "PASSED"]


ESCAPES = [
    "See [x](../other/../../../outside.txt).\n",
    "See [x](../example/../../../outside.txt).\n",
    "See [x](~/../../../outside.txt).\n",
    "See [x](../../foo.txt).\n",
    # The caller skip patterns are matched against link text too (`${`, `node_modules/`).
    "See [x](../../${A}/../outside.txt).\n",
    "See [x](../node_modules/../../outside.txt).\n",
]


@pytest.mark.parametrize("body", ESCAPES)
def test_escaping_example_shaped_link_is_reported(tmp_path: Path, body: str) -> None:
    rows = _rows(tmp_path, body)
    assert [lvl for lvl, _m in rows] == ["MINOR"], rows
    assert "Path escapes plugin root" in rows[0][1]


BENIGN = [
    "See [x](../other/file.md).\n",
    "See [x](../example/file.md).\n",
    "See [x]({path}/file.md).\n",
    "See [x](<placeholder>/file.md).\n",
    "See [x](~/notes.md).\n",
    "See [x](docs/foo.md).\n",
    "See [x](**/*.md).\n",
    "See [x](my-plugin/README.md).\n",
    "See [x](${CLAUDE_PLUGIN_ROOT}/skills/x.md).\n",
    "See [x](node_modules/pkg/README.md).\n",
]


@pytest.mark.parametrize("body", BENIGN)
def test_in_root_template_link_stays_silent(tmp_path: Path, body: str) -> None:
    assert _rows(tmp_path, body) == []


def test_plain_escape_control_still_reported(tmp_path: Path) -> None:
    rows = _rows(tmp_path, "See [x](../../outside.txt).\n")
    assert [lvl for lvl, _m in rows] == ["MINOR"], rows



@pytest.mark.parametrize("body", ["See [x](<a>\x00b.md).\n", "See [x](a\x00b.md).\n", "Read `a/\x00b.md` now.\n"])
def test_nul_in_path_fails_safe_not_crash(tmp_path: Path, body: str) -> None:
    """An embedded NUL makes resolve() raise ValueError. C7 resolves every link before the
    template skip, so the escape helpers must fail safe (an escape row) instead of crashing
    the markdown phase (HEAD raised on the plain and backtick forms already)."""
    rows = _rows(tmp_path, body)
    assert [lvl for lvl, _m in rows] == ["MINOR"], rows
