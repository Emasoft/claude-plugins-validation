"""Lane A3: the thread-local executed-mod-file scope of cpv_validation_common must never leak.

`executed_mod_file_scope(active)` marks the file being scanned on THIS thread as an executed mod file, so no
test-path rule may class it as a test. A leak (into the next file, or into another thread) would silently
change how unrelated files are judged. Every case runs the real context manager; no mocks.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) in sys.path:
    sys.path.remove(str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS))

from cpv_validation_common import (  # noqa: E402
    executed_mod_file_scope,
    in_executed_mod_file_scope,
)


def test_default_is_false() -> None:
    assert in_executed_mod_file_scope() is False


def test_true_inside_false_after_exit() -> None:
    with executed_mod_file_scope(True):
        assert in_executed_mod_file_scope() is True
    assert in_executed_mod_file_scope() is False


def test_restored_after_exception() -> None:
    with pytest.raises(RuntimeError):
        with executed_mod_file_scope(True):
            assert in_executed_mod_file_scope() is True
            raise RuntimeError("boom")
    assert in_executed_mod_file_scope() is False


def test_nesting_restores_each_level() -> None:
    with executed_mod_file_scope(True):
        assert in_executed_mod_file_scope() is True
        with executed_mod_file_scope(False):
            assert in_executed_mod_file_scope() is False
        assert in_executed_mod_file_scope() is True
    assert in_executed_mod_file_scope() is False


def test_other_thread_does_not_see_main_thread_scope() -> None:
    seen: dict[str, bool] = {}

    def worker() -> None:
        seen["before"] = in_executed_mod_file_scope()
        with executed_mod_file_scope(True):
            seen["inside"] = in_executed_mod_file_scope()
        seen["after"] = in_executed_mod_file_scope()

    with executed_mod_file_scope(True):
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        assert seen == {"before": False, "inside": True, "after": False}
        assert in_executed_mod_file_scope() is True
    assert in_executed_mod_file_scope() is False


def test_worker_thread_scope_does_not_leak_to_main_thread() -> None:
    seen: dict[str, bool] = {}

    def worker() -> None:
        with executed_mod_file_scope(True):
            seen["inside"] = in_executed_mod_file_scope()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert seen == {"inside": True}
    assert in_executed_mod_file_scope() is False
