#!/usr/bin/env python3
"""TRDD-IZ4GB2KF follow-up: the cpv-validate console entry must arm the #190 watchdog.

After the arm moved out of validate_plugin.main() into _run_cli(), scripts/cli.py
validate_plugin() (the `cpv-validate` console_scripts entry) still called main()
directly, so that entry ran with no wall-clock bound at all. It must go through
_run_cli(). The control keeps the other half of the contract: an in-process
main() (tests, launcher) must still NOT arm.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import cli  # noqa: E402
import cpv_watchdog  # noqa: E402
import validate_plugin as vp  # noqa: E402


def teardown_module() -> None:
    cpv_watchdog._reset()


def test_cpv_validate_entry_arms_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    """cli.validate_plugin() must arm the watchdog before main() runs."""
    cpv_watchdog._reset()
    # _no_bytecode_cache mutates sys.pycache_prefix and os.environ for the whole
    # process; the arm is what is under test, not the bytecode isolation.
    monkeypatch.setattr(cli, "_no_bytecode_cache", lambda: None)
    monkeypatch.setattr(sys, "argv", ["cpv-validate", "--help"])
    try:
        with pytest.raises(SystemExit):
            cli.validate_plugin()
        assert cpv_watchdog._armed is True
        assert cpv_watchdog._timer is not None
    finally:
        cpv_watchdog._reset()


def test_in_process_main_still_does_not_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the fix must not move the arm back into main()."""
    cpv_watchdog._reset()
    monkeypatch.setattr(sys, "argv", ["validate_plugin", "--help"])
    try:
        with pytest.raises(SystemExit):
            vp.main()
        assert cpv_watchdog._armed is False
        assert cpv_watchdog._timer is None
    finally:
        cpv_watchdog._reset()
