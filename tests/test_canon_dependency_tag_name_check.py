"""The canon publish.py dependency tag name is checked before it reaches git.

`_dependency_tag_name` builds `{plugin-name}--v{version}` from plugin.json and the tag is
passed positionally to `git tag -a`, `git tag -d`, `git rev-parse` and `git push`. A name
starting with "-" would be read by git as an option, so only a lowercase kebab name
(CPV's own rule, `[a-z0-9]+(-[a-z0-9]+)*`) may produce a tag. Any other name stops the
publish (SystemExit, non-zero): skipping the tag would ship a release dependents cannot
resolve. A missing plugin.json still returns None, as before.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import generate_plugin_repo as gen  # noqa: E402


@pytest.fixture(scope="module")
def canon(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    """Render the canon publish.py template and import it from a tmp dir."""
    params = gen.PluginParams(
        name="sample-mod",
        description="d",
        author="T",
        author_email="t@example.com",
        github_owner="acme",
        marketplace="acme-market",
        github_repo="sample-repo",
    )
    out = tmp_path_factory.mktemp("canon_render") / "publish_rendered.py"
    out.write_text(gen.gen_publish_py(params), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("publish_rendered_dep_tag", out)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _plugin_root(tmp_path: Path, name: str) -> Path:
    manifest_dir = tmp_path / ".claude-plugin"
    manifest_dir.mkdir()
    (manifest_dir / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    return tmp_path


def test_valid_name_gives_dependency_tag(canon: ModuleType, tmp_path: Path) -> None:
    root = _plugin_root(tmp_path, "good-plugin")
    assert canon._dependency_tag_name(root, "1.2.3") == "good-plugin--v1.2.3"


def test_missing_manifest_gives_none(canon: ModuleType, tmp_path: Path) -> None:
    assert canon._dependency_tag_name(tmp_path, "1.2.3") is None


@pytest.mark.parametrize("bad", ["-d", "--force", "Bad Name"])
def test_unsafe_or_invalid_name_stops_the_publish(
    canon: ModuleType, tmp_path: Path, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _plugin_root(tmp_path, bad)
    with pytest.raises(SystemExit) as exc:
        canon._dependency_tag_name(root, "1.2.3")
    assert exc.value.code not in (0, None)
    assert repr(bad) in capsys.readouterr().out
