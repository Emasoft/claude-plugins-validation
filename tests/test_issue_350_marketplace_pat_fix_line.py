"""Issue 350: the BLOCKED fix line of the generated publish.py names only a script that exists."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from generate_plugin_repo import PluginParams, gen_publish_py  # noqa: E402


def _py() -> str:
    return gen_publish_py(
        PluginParams(
            name="test-plugin",
            description="test",
            author="X",
            author_email="x@x",
            python_version="3.12",
            github_owner="Emasoft",
            marketplace="test-marketplace",
        )
    )


def test_generated_publish_py_still_compiles() -> None:
    # The fix line holds nested quotes; a template quoting slip would not compile.
    compile(_py(), "publish.py", "exec")


def test_fix_line_names_the_helper_only_when_the_repo_has_it() -> None:
    py = _py()
    assert '(root / "scripts" / "set_marketplace_pat.py").is_file()' in py
    # Without the helper the line prints a command that works wherever gh does.
    assert 'printf %s \\"$MARKETPLACE_PAT\\" | gh secret set MARKETPLACE_PAT --repo' in py


def test_fix_line_no_longer_names_the_helper_unconditionally() -> None:
    py = _py()
    unconditional = "Fix: uv run python scripts/set_marketplace_pat.py {_current_repo_slug(root)"
    assert unconditional not in py
