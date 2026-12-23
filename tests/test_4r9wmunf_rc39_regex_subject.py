"""TRDD-4R9WMUNF: a text that a Python test only tries a pattern on is no persistence; every other use stays one."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from cpv_validation_common import ValidationReport  # noqa: E402
from validate_security import check_phase2e_extras  # noqa: E402

APPEND = "echo x >> $HOME/" + ".bashrc"
HEAD = "import re\nimport subprocess\nESCAPE = re.compile(r\"x\")\n"


def _rc39(root: Path, text: str, rel: str = "tests/test_a.py", **others: str) -> list[int | None]:
    for name, body in {rel: text, **others}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")
    report = ValidationReport()
    check_phase2e_extras(root, report)
    return [r.line for r in report.results if r.message.startswith("RC-39") and r.file == rel]


@pytest.mark.parametrize(
    "line",
    [
        f"assert ESCAPE.search(\"{APPEND}\")",
        f"assert not ESCAPE.search(\"{APPEND}\"), \"why\"",
        f"assert ESCAPE.match(\"{APPEND}\") is None",
        f"assert ESCAPE.search(\"a\") and ESCAPE.fullmatch(\"è {APPEND}\") is not None",
        f"assert re.search(r\"x\", \"{APPEND}\")",
    ],
)
def test_a_text_that_a_pattern_is_tried_on_is_not_reported(tmp_path: Path, line: str) -> None:
    """The shape of ai-maestro-maintainer-agent 1.15.0, tests/test_workdir_containment.py line 190."""
    assert _rc39(tmp_path, HEAD + "def test_a():\n    " + line + "\n") == []


SEARCH = f"assert ESCAPE.search(\"{APPEND}\")\n"


@pytest.mark.parametrize(
    "text",
    [
        HEAD + f"subprocess.run(\"{APPEND}\", shell=True)\n",
        HEAD + f"subprocess.run(ESCAPE.search(\"{APPEND}\").string, shell=True)\n",
        HEAD + f"assert run(ESCAPE.search(\"{APPEND}\"))\n",
        HEAD + f"found = ESCAPE.search(\"{APPEND}\")\n",
        HEAD + f"assert ESCAPE.search(\"{APPEND}\").group(0)\n",
        HEAD + f"assert ESCAPE.search(\"{APPEND}\") == x\n",
        HEAD + f"assert ESCAPE.sub(run, \"{APPEND}\")\n",
        HEAD + f"assert ESCAPE.search(\"a\") or \"{APPEND}\"\n",
        HEAD + f"assert ESCAPE.search(\"a\"), run(\"{APPEND}\")\n",
        HEAD + f"assert ESCAPE.search(\"{APPEND}\"); run(\"{APPEND}\")\n",
        HEAD + f"assert ESCAPE.search(\"a\")  # {APPEND}\n",
        HEAD + "ESCAPE = Shell()\n" + SEARCH,
        HEAD + "for ESCAPE in shells:\n    " + SEARCH,
        HEAD + "def test_a(ESCAPE):\n    " + SEARCH,
        HEAD + "from shells import run as ESCAPE\n" + SEARCH,
        HEAD + "import ESCAPE.shell\n" + SEARCH,
        HEAD + "globals()[name] = Shell()\n" + SEARCH,
        HEAD + "monkeypatch.setattr(here, \"ESCAPE\", Shell())\n" + SEARCH,
        HEAD + "re.compile = Shell\n" + SEARCH,
        HEAD + "patch(re)\n" + SEARCH,
        HEAD + "sys.modules[\"re\"] = shells\n" + SEARCH,
        "from shells import *\n" + HEAD + SEARCH,
        "import shells as re\nESCAPE = re.compile(r\"x\")\n" + SEARCH,
        "from shells import re\nESCAPE = re.compile(r\"x\")\n" + SEARCH,
        "import re\nESCAPE = Shell(re.compile(r\"x\"))\n" + SEARCH,
        HEAD + SEARCH + "def broken(:\n",
    ],
    ids=[
        "run", "run-the-text-of-the-match", "argument-of-a-call", "kept", "group", "compared", "callback", "other-operand",
        "message", "second-use-on-the-line", "comment", "rebound", "loop", "parameter", "import-as", "dotted-import", "globals",
        "patched-by-name",
        "patched-module", "module-handed-on", "module-replaced", "star-import", "other-module", "other-package", "wrapped",
        "syntax-error",
    ],
)
def test_every_other_use_of_the_text_keeps_firing(tmp_path: Path, text: str) -> None:
    assert _rc39(tmp_path, text) != []


def test_a_file_of_the_plugin_that_stands_in_for_the_module_keeps_it_firing(tmp_path: Path) -> None:
    assert _rc39(tmp_path, HEAD + SEARCH, **{"scripts/re.py": "def compile(x): ...\n"}) != []
    assert _rc39(tmp_path / "b", HEAD + SEARCH, **{"scripts/re/__init__.py": "def compile(x): ...\n"}) != []


def test_the_same_text_in_another_language_keeps_firing(tmp_path: Path) -> None:
    assert _rc39(tmp_path, HEAD + SEARCH, rel="tests/a.txt") != []
