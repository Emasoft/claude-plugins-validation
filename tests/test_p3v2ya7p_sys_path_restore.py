"""P3V2YA7P: a test file must not leave sys.path entries behind for the next one."""

from __future__ import annotations

import sys

from tests.conftest import _sys_path_restored


def test_the_module_guard_is_active(request) -> None:
    assert "_restore_sys_path_per_module" in request.fixturenames


def test_the_guard_removes_an_added_entry(tmp_path) -> None:
    guard = _sys_path_restored()
    next(guard)
    sys.path.insert(0, str(tmp_path))
    assert next(guard, None) is None
    assert str(tmp_path) not in sys.path
