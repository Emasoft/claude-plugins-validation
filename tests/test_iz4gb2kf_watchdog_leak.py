#!/usr/bin/env python3
"""TRDD-IZ4GB2KF — the watchdog timer handle was dropped by arm().

THE DEFECT. arm() created the threading.Timer as a local and never stored the
handle, so it could never be cancelled, and the module had no disarm/reset at
all. Tests that called vp.main() in-process armed a REAL 1800s timer that
leaked and later killed the whole pytest suite with os._exit(124) — under
pytest fd capture the diagnostic was destroyed unread (an invisible 2-byte
output file). The fix: arm() stores the handle module-globally, a private
_reset() cancels it for test isolation, and the arm moved out of main() (which
tests call in-process) to the process entry points (_run_cli here, and
remote_validation.py main()).
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import cpv_watchdog  # noqa: E402
import validate_plugin as vp  # noqa: E402


def teardown_module() -> None:
    # Never leak an armed timer into the rest of the suite — the exact bug
    # this file guards against.
    cpv_watchdog._reset()


def test_arm_stores_timer_handle():
    """arm() must keep the timer handle, or it can never be cancelled."""
    cpv_watchdog._reset()
    try:
        assert cpv_watchdog.arm(budget_s=3600.0) is True
        assert cpv_watchdog._timer is not None
    finally:
        cpv_watchdog._reset()


def test_reset_cancels_timer_and_rearms():
    """_reset() clears state so a later arm() works (re-arm after reset)."""
    cpv_watchdog._reset()
    assert cpv_watchdog.arm(budget_s=3600.0) is True
    cpv_watchdog._reset()
    assert cpv_watchdog._armed is False
    assert cpv_watchdog._timer is None
    # Re-arm must be possible after a reset — a _reset that permanently
    # wedged the module would break every later arm site.
    assert cpv_watchdog.arm(budget_s=3600.0) is True
    cpv_watchdog._reset()


def test_main_in_process_does_not_arm(monkeypatch):
    """The core regression: an in-process main() must not arm anything.

    main() is called in-process by tests and the launcher; the arm lives at
    process entry points only (_run_cli / remote_validation.py main()).
    """
    cpv_watchdog._reset()
    monkeypatch.setattr(sys, "argv", ["validate_plugin", "--help"])
    try:
        # --help makes argparse raise SystemExit(0) before any validation
        # runs — the cheapest early return main() has.
        try:
            vp.main()
        except SystemExit:
            pass  # argparse prints help and exits; the arm must not have fired
        assert cpv_watchdog._armed is False
        assert cpv_watchdog._timer is None
    finally:
        cpv_watchdog._reset()


def test_main_block_arms(monkeypatch):
    """The __main__ path (_run_cli) must still arm the watchdog."""
    cpv_watchdog._reset()
    monkeypatch.setattr(sys, "argv", ["validate_plugin", "--help"])
    try:
        try:
            vp._run_cli()
        except SystemExit:
            # --help / argparse exit — the arm happened before main() ran.
            pass
        assert cpv_watchdog._armed is True
        assert cpv_watchdog._timer is not None
    finally:
        cpv_watchdog._reset()
