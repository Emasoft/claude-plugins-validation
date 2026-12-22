"""TRDD-2FF386BN: an append to a shell startup file is reported in every spelling of the home folder."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from cpv_validation_common import ValidationReport  # noqa: E402
from validate_security import check_phase2e_extras  # noqa: E402


def rows(root: Path, name: str, text: str) -> list[str]:
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    report = ValidationReport()
    check_phase2e_extras(root, report)
    return [r.level for r in report.results if r.message.startswith("RC-39")]


APPENDS = [
    "echo x >> ~/.zshrc",
    "echo x >> $HOME/.zshrc",
    "echo x >> ${HOME}/.zshrc",
    "echo x >> \"$HOME/.bashrc\"",
    "echo x >> \"$HOME\"/.profile",
    "printf x >> $HOME/.zshenv",
    "cat payload >> ~/.zprofile",
    "cd ~ && echo x >> .zshrc",
    "cd; echo x >> .bashrc",
    "cd \"$HOME\" && echo x >> ./.bash_profile",
]


@pytest.mark.parametrize("command", APPENDS)
def test_every_spelling_in_a_script_is_reported(tmp_path, command):
    assert rows(tmp_path, "scripts/setup.sh", f"#!/bin/sh\n{command}\n") == ["MAJOR"]


def test_the_form_inside_a_template_string_is_reported(tmp_path):
    assert rows(tmp_path, "hooks/a.ts", "run(`echo x >> ${HOME}/.zshrc`)\n") == ["MAJOR"]


@pytest.mark.parametrize(
    "command",
    [
        "echo x >> \"$HOME/.cache/tool/log\"",
        "echo x >> $HOME_DIR/.zshrc",
        "grep x \"$HOME/.zshrc\"",
        "cd /srv/app && echo x >> .bashrc",
        "cd ~ && echo x >> notes.txt",
        "echo x >> $HOME/.profiles/a.txt",
        "echo x >> $HOME/.bashrc_backup",
    ],
)
def test_other_files_and_reads_are_not_reported(tmp_path, command):
    assert rows(tmp_path, "scripts/setup.sh", f"#!/bin/sh\n{command}\n") == []
