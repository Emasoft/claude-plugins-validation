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


CD_HOME = [
    "cd ~",
    "cd",
    "cd $HOME",
    'cd "$HOME"',
    "cd ~  # go home",
    "cd ~ || exit 1",
    "cd ~;",
    'cd "$HOME" && ls',
    "cd /srv/app && make; cd ~",
    "pushd ~",
    "if cd ~; then",
]


@pytest.mark.parametrize("command", CD_HOME)
def test_a_relative_append_on_a_later_line_is_reported(tmp_path, command):
    assert rows(tmp_path, "scripts/setup.sh", f"#!/bin/sh\n{command}\nprintf ok\necho x >> .zshrc\n") == ["MAJOR"]


@pytest.mark.parametrize(
    "script",
    [
        "echo x >> .zshrc\n",
        "cd ~\ncd /srv/app\necho x >> .bashrc\n",
        'cd ~\ncd "$APP" && make\necho x >> .bashrc\n',
        "cd ~\npushd /srv/app\necho x >> .bashrc\n",
        "cd /srv/app\necho x >> .bashrc\n",
        "cd ~\necho x >> notes.txt\n",
        "echo cd ~ is a command\necho x >> .bashrc\n",
        "(cd ~ && ls)\necho x >> .bashrc\n",
        "cd ~ && cd /srv/app\necho x >> .bashrc\n",
        "# cd ~\necho x >> .bashrc\n",
        "git-cd ~\necho x >> .bashrc\n",
    ],
    ids=["no-cd", "moved-on", "moved-on-in-a-list", "pushd", "other-folder", "other-file", "cd-in-text", "subshell", "moved-on-same-line", "comment", "other-command"],
)
def test_a_relative_append_outside_the_home_folder_is_not_reported(tmp_path, script):
    assert rows(tmp_path, "scripts/setup.sh", f"#!/bin/sh\n{script}") == []
