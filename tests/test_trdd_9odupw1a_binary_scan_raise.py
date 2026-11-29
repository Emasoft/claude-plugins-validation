"""TRDD-9ODUPW1A: a binary scan that raises is a blocking finding and is never cached as clean."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_skillaudit_native as native  # noqa: E402


def _make_plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        '{"name":"nineodu","version":"1.0.0","description":"A binary scan raise test plugin."}',
        encoding="utf-8",
    )
    return root


def _cache_env(monkeypatch: pytest.MonkeyPatch, cache_dir: Path) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    monkeypatch.setenv("CPV_SCAN_CACHE", "1")
    monkeypatch.delenv("CPV_SCAN_CACHE_DEEP", raising=False)
    monkeypatch.setenv("CPV_SCAN_CACHE_DIR", str(cache_dir))
    puts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_get(*args: Any, **kwargs: Any) -> None:
        return None

    def fake_put(*args: Any, **kwargs: Any) -> None:
        puts.append((args, kwargs))

    monkeypatch.setattr(native, "_scan_cache_get", fake_get)
    monkeypatch.setattr(native, "_scan_cache_put", fake_put)
    return puts


def test_binary_scan_raise_emits_blocking_finding_and_skips_cache_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TRDD-9ODUPW1A: the raise yields a critical finding naming file and exception type, and no PUT."""
    plugin = _make_plugin(tmp_path)
    (plugin / "data.bin").write_bytes(b"\x00\x01\x02\x03" + bytes(range(256)) * 4)
    puts = _cache_env(monkeypatch, tmp_path / "cache")

    def boom(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("scanner crashed")

    monkeypatch.setattr(native, "_binary_scan_binary", boom)
    result = native.run_skillaudit_scan(plugin)

    blocking = [f for f in result.findings if f.severity in ("critical", "major")]
    assert blocking, f"a raising binary scan must emit a --strict blocking finding, saw {result.findings}"
    assert any("data.bin" in f.file_path and "RuntimeError" in f.message for f in blocking), blocking
    assert not [p for p in puts if p[1].get("file_ext") == "binary:.bin"], "a crashed scan must not be cached"


def test_text_scan_raise_propagates_and_skips_cache_put(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TRDD-9ODUPW1A: the text path has no swallow, so a raising scan_content writes no cache row."""
    plugin = _make_plugin(tmp_path)
    readme = plugin / "README.md"
    readme.write_text("# Demo\n\nSome plain prose about the plugin.\n", encoding="utf-8")
    puts = _cache_env(monkeypatch, tmp_path / "cache")
    monkeypatch.setenv(native._WORKER_ENV_PLUGIN_ROOT, str(plugin))

    def boom(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("scanner crashed")

    monkeypatch.setattr(native, "scan_content", boom)
    with pytest.raises(RuntimeError):
        native._scan_one_file_skillaudit(readme)
    assert not puts
