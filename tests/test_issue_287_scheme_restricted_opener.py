"""Issue #287: the canon fetches must use a scheme-restricted opener, not urlopen.

semgrep's dynamic-urllib-use-detected (p/security-audit) flags every
urllib.request.urlopen call because urlopen accepts any scheme (file:, ftp:,
data:). The fix is a hardened opener that can only speak https, so the finding
is removed by removing the capability, not by hiding the call. Real files, the
real semgrep binary; no mocks.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import generate_plugin_repo as gen  # noqa: E402
from test_canon_143_genrepo import (
    _params,  # type: ignore[import-not-found]  # noqa: E402
)

OWN_PUBLISH = REPO_ROOT / "scripts" / "publish.py"
_RULE = "dynamic-urllib-use-detected"
_FORBIDDEN_HANDLERS = {"FileHandler", "FTPHandler", "DataHandler", "UnknownHandler", "build_opener"}
_NETWORK_ERROR = re.compile(
    r"download|connection|network|resolve|timed out|timeout|ssl|certificate|unreachable|semgrep\.dev",
    re.IGNORECASE,
)


def _rendered() -> str:
    return str(gen.gen_publish_py(_params()))


def _urlopen_lines(tree: ast.AST) -> list[int]:
    """Line numbers of every urllib.request.urlopen(...) call in the tree."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "urlopen"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "request"
    ]


def _names(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Name):
            found.add(node.id)
    return found


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def rendered_file(tmp_path: Path) -> Path:
    path = tmp_path / "emitted_publish.py"
    path.write_text(_rendered(), encoding="utf-8")
    return path


def test_no_urlopen_call_in_rendered_template() -> None:
    """The rendered canon publish.py has no urllib.request.urlopen( call."""
    assert _urlopen_lines(ast.parse(_rendered())) == []


def test_no_urlopen_call_in_own_publish() -> None:
    """CPV's own scripts/publish.py has no urllib.request.urlopen( call."""
    assert _urlopen_lines(ast.parse(OWN_PUBLISH.read_text(encoding="utf-8"))) == []


def test_template_opener_registers_only_https_handlers() -> None:
    """The template builds an OpenerDirector and names no file/ftp/data handler."""
    names = _names(ast.parse(_rendered()))
    assert "OpenerDirector" in names
    assert "HTTPSHandler" in names
    assert names & _FORBIDDEN_HANDLERS == set()


def test_own_publish_opener_registers_only_https_handlers() -> None:
    """scripts/publish.py builds an OpenerDirector and names no file/ftp/data handler."""
    names = _names(ast.parse(OWN_PUBLISH.read_text(encoding="utf-8")))
    assert "OpenerDirector" in names
    assert "HTTPSHandler" in names
    assert names & _FORBIDDEN_HANDLERS == set()


def _file_url_payload(tmp_path: Path) -> str:
    target = tmp_path / "x.json"
    target.write_text(json.dumps({"version": "9.9.9"}), encoding="utf-8")
    return target.resolve().as_uri()


def test_rendered_template_refuses_file_scheme(rendered_file: Path, tmp_path: Path) -> None:
    """The emitted fetch_latest_canon_version returns None for a file: URL, not its content."""
    module = _load(rendered_file, "emitted_publish_287")
    module.CANON_LATEST_URL = _file_url_payload(tmp_path)
    assert module.fetch_latest_canon_version() is None


def test_own_publish_refuses_file_scheme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CPV's own fetch_latest_canon_version returns None for a file: URL, not its content."""
    import publish as own_publish

    monkeypatch.setattr(own_publish, "CANON_LATEST_URL", _file_url_payload(tmp_path))
    assert own_publish.fetch_latest_canon_version() is None


def test_semgrep_dynamic_urllib_rule_is_silent(rendered_file: Path, tmp_path: Path) -> None:
    """Real semgrep p/security-audit: no dynamic-urllib hit on either publish.py; the probe fires on a control."""
    if shutil.which("semgrep") is None:
        pytest.skip("semgrep not installed")
    control = tmp_path / "control_urlopen.py"
    control.write_text(
        "import urllib.request\nurllib.request.urlopen(urllib.request.Request(u), timeout=5)\n",
        encoding="utf-8",
    )
    own_copy = tmp_path / "own_publish.py"
    own_copy.write_text(OWN_PUBLISH.read_text(encoding="utf-8"), encoding="utf-8")
    res = subprocess.run(
        [
            "semgrep",
            "--config",
            "p/security-audit",
            "--json",
            "--metrics=off",
            "--no-git-ignore",
            str(control),
            str(rendered_file),
            str(own_copy),
        ],
        capture_output=True,
        text=True,
        timeout=900,
        cwd=tmp_path,
    )
    if res.returncode != 0:
        if _NETWORK_ERROR.search(res.stderr):
            pytest.skip(f"semgrep pack unavailable: {res.stderr.strip()}")
        pytest.fail(f"semgrep exited {res.returncode}: {res.stderr}")
    hits: dict[str, list[int]] = {}
    for result in json.loads(res.stdout)["results"]:
        if result["check_id"].endswith(_RULE):
            hits.setdefault(Path(result["path"]).name, []).append(result["start"]["line"])
    assert "control_urlopen.py" in hits, "positive control: the probe must flag a plain urlopen"
    assert hits.pop("control_urlopen.py")
    assert hits == {}, f"dynamic-urllib-use-detected still fires: {hits}"
