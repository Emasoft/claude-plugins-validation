"""TRDD-PSPT83M8: the skillaudit scan cache key carries a hash of the scanner code."""

from __future__ import annotations

import os
import secrets
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_scan_cache  # noqa: E402
import cpv_skillaudit_native as native  # noqa: E402


def _make_plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        '{"name":"pspt","version":"1.0.0","description":"A scan cache key test plugin."}',
        encoding="utf-8",
    )
    return root


def _cache_env(monkeypatch: pytest.MonkeyPatch, cache_dir: Path) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "1")
    monkeypatch.delenv("CPV_SCAN_CACHE_DEEP", raising=False)
    monkeypatch.setenv("CPV_SCAN_CACHE_DIR", str(cache_dir))


def test_scanner_code_hash_tracks_every_scanner_file(tmp_path: Path) -> None:
    """TRDD-PSPT83M8: the scanner code hash changes with any .py or rules file and ignores other files."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "rules").mkdir()
    (tmp_path / "__pycache__").mkdir()
    tracked = [tmp_path / "a.py", tmp_path / "sub" / "b.py", tmp_path / "rules" / "catalog.json"]
    ignored = [tmp_path / "notes.txt", tmp_path / "__pycache__" / "x.pyc", tmp_path / "__pycache__" / "y.py"]
    for file in tracked + ignored:
        file.write_bytes(b"one")

    base = native._scanner_code_hash(tmp_path)
    assert base == native._scanner_code_hash(tmp_path)

    for file in tracked:
        file.write_bytes(b"onf")
        assert native._scanner_code_hash(tmp_path) != base, f"{file.name} must change the hash"
        file.write_bytes(b"one")
        assert native._scanner_code_hash(tmp_path) == base

    for file in ignored:
        file.write_bytes(b"changed")
        assert native._scanner_code_hash(tmp_path) == base, f"{file.name} must not change the hash"
        file.write_bytes(b"one")


def test_scanner_code_hash_includes_python_version(tmp_path: Path) -> None:
    """TRDD-PSPT83M8: the scanner code hash changes with the Python minor version."""
    (tmp_path / "a.py").write_bytes(b"one")
    first = native._scanner_code_hash(tmp_path, python_version=(3, 12))
    assert first == native._scanner_code_hash(tmp_path, python_version=(3, 12))
    assert native._scanner_code_hash(tmp_path, python_version=(3, 13)) != first
    assert native._scanner_code_hash(tmp_path) == native._scanner_code_hash(
        tmp_path, python_version=sys.version_info[:2]
    )


def test_cache_calls_carry_code_version_for_text_and_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TRDD-PSPT83M8: every cache GET and PUT, text and binary, passes the version plus code hash."""
    plugin = _make_plugin(tmp_path)
    (plugin / "README.md").write_text("# Demo\n\nSome plain prose about the plugin.\n", encoding="utf-8")
    (plugin / "data.bin").write_bytes(b"\x00\x01\x02\x03" + bytes(range(256)) * 4)
    _cache_env(monkeypatch, tmp_path / "cache")

    gets: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    puts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_get(*args: Any, **kwargs: Any) -> None:
        gets.append((args, kwargs))

    def fake_put(*args: Any, **kwargs: Any) -> None:
        puts.append((args, kwargs))

    monkeypatch.setattr(native, "_scan_cache_get", fake_get)
    monkeypatch.setattr(native, "_scan_cache_put", fake_put)
    native.run_skillaudit_scan(plugin)

    for label, calls in (("GET", gets), ("PUT", puts)):
        exts = {kwargs.get("file_ext") for _, kwargs in calls}
        assert ".md" in exts, f"{label} must cover the text path, saw {exts}"
        assert "binary:.bin" in exts, f"{label} must cover the binary path, saw {exts}"
        for args, _ in calls:
            assert args[2] == native._cache_version()
            assert "+" in args[2]


def test_cache_hit_needs_the_same_code_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TRDD-PSPT83M8: a cached verdict is reused only while the scanner code hash is unchanged."""
    plugin = _make_plugin(tmp_path)
    (plugin / "README.md").write_text("# Demo\n\nSome plain prose about the plugin.\n", encoding="utf-8")
    _cache_env(monkeypatch, tmp_path / "cache")

    calls = {"n": 0}
    real_scan_content = native.scan_content

    def counting_scan_content(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        return real_scan_content(*args, **kwargs)

    monkeypatch.setattr(native, "scan_content", counting_scan_content)

    native.run_skillaudit_scan(plugin)
    assert calls["n"] >= 1
    calls["n"] = 0
    native.run_skillaudit_scan(plugin)
    assert calls["n"] == 0, "same code hash must hit the cache"

    monkeypatch.setattr(native, "_SCANNER_CODE_HASH", "0" * 64 + "-other")
    native.run_skillaudit_scan(plugin)
    assert calls["n"] >= 1, "a different code hash must miss the cache"


def test_entry_cached_by_other_scanner_code_does_not_hide_a_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TRDD-PSPT83M8: an empty verdict cached under the bare version key must not hide a current finding."""
    from cpv_scan_cache import put_cached_findings

    plugin = _make_plugin(tmp_path)
    skill = plugin / "skills" / "x" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    content = "---\nname: x\ndescription: Demo skill.\n---\n# X\n\nA prose line with a&#8203;b inside.\n"
    skill.write_text(content, encoding="utf-8")
    _cache_env(monkeypatch, tmp_path / "cache")

    precondition = [f for f in native.scan_content(content, "skills/x/SKILL.md") if f.get("ruleId") == "INVISIBLE_TEXT"]
    assert precondition, "scan_content must report INVISIBLE_TEXT for the fixture"
    assert all(f.get("suppressed") is False for f in precondition), "the fixture finding must not be suppressed"

    # The key any tree of the same version writes: (content, catalog, version, ext), no code hash.
    # Seeded under the path-bound key the scanner computes (TRDD-78DSJXL7), so only the version column can
    # make it miss. Master has no _cache_key and keys entries by the bare content hash.
    key_fn = getattr(native, "_cache_key", None)
    seed_key = key_fn(native._content_hash(content), "skills/x/SKILL.md") if key_fn else native._content_hash(content)

    def finding_hits() -> list[Any]:
        result = native.run_skillaudit_scan(plugin)
        return [
            f for f in result.findings if f.rule_id == "INVISIBLE_TEXT" and (f.file_path or "").endswith("SKILL.md")
        ]

    # Control: the SAME key under the CURRENT version is a hit and hides the finding. This proves the seed key
    # equals the key the scan computes, so the version-only seed below can only miss on the version column.
    current_version = native._cache_version() if hasattr(native, "_cache_version") else native.__version__
    _cache_env(monkeypatch, tmp_path / "control_cache")
    put_cached_findings(seed_key, native._CATALOG_HASH, current_version, [], file_ext=".md")
    assert finding_hits() == [], "control: an entry under the current key must be a hit and hide the finding"

    _cache_env(monkeypatch, tmp_path / "cache")
    put_cached_findings(seed_key, native._CATALOG_HASH, native.__version__, [], file_ext=".md")
    assert finding_hits(), "the stale empty verdict must not hide the INVISIBLE_TEXT finding"


@pytest.mark.parametrize(
    "make_error",
    [lambda: OSError("simulated unreadable scanner file"), lambda: UnicodeEncodeError("utf-8", "x", 0, 1, "simulated")],
    ids=["OSError", "UnicodeEncodeError"],
)
def test_hash_failure_disables_cache_with_one_stderr_line(
    make_error: Callable[[], Exception],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """TRDD-PSPT83M8: a failing scanner code hash is computed once, switches the cache off and logs one line."""
    plugin = _make_plugin(tmp_path)
    (plugin / "README.md").write_text("# Demo\n\nSome plain prose about the plugin.\n", encoding="utf-8")
    (plugin / "NOTES.md").write_text("# Notes\n\nMore plain prose about the plugin.\n", encoding="utf-8")
    _cache_env(monkeypatch, tmp_path / "cache")

    attempts = {"n": 0}

    def failing_hash(scripts_dir: Path) -> str:
        attempts["n"] += 1
        raise make_error()

    monkeypatch.setattr(native, "_scanner_code_hash", failing_hash)
    monkeypatch.setattr(native, "_SCANNER_CODE_HASH", None)
    monkeypatch.setattr(native, "_SCANNER_CODE_HASH_FAILED", False)

    result = native.run_skillaudit_scan(plugin)

    assert result.files_scanned >= 3
    assert attempts["n"] == 1, "the hash must not be retried on every cache call"
    assert capsys.readouterr().err.count("scan cache disabled") == 1


def test_cache_enabled_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """TRDD-PSPT83M8: the cache is off when the cache module is missing or the code hash failed."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "1")
    monkeypatch.setattr(native, "_CACHE_AVAILABLE", True)
    monkeypatch.setattr(native, "_SCANNER_CODE_HASH_FAILED", False)
    assert native._cache_enabled() is True

    monkeypatch.setattr(native, "_CACHE_AVAILABLE", False)
    assert native._cache_enabled() is False

    monkeypatch.setattr(native, "_CACHE_AVAILABLE", True)
    monkeypatch.setattr(native, "_SCANNER_CODE_HASH_FAILED", True)
    assert native._cache_enabled() is False


def test_session_isolation_routes_the_cache_to_the_isolated_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TRDD-PSPT83M8: the cache database path resolved for this process is inside the session-isolated folder."""
    plugin = _make_plugin(tmp_path)
    content = f"# Canary\n\nUnique canary prose {secrets.token_hex(16)} for the isolation check.\n"
    (plugin / "README.md").write_text(content, encoding="utf-8")
    monkeypatch.setenv("CPV_SCAN_CACHE", "1")
    monkeypatch.delenv("CPV_SCAN_CACHE_DEEP", raising=False)
    # CPV_SCAN_CACHE_DIR is deliberately NOT set here: the session fixture value must be in force.
    isolated = Path(os.environ["CPV_SCAN_CACHE_DIR"]).resolve()

    native.run_skillaudit_scan(plugin)
    # TRDD-78DSJXL7: the row is keyed by the path-bound key the scanner computes. Master has no
    # _cache_key and keys rows by the bare content hash.
    key_fn = getattr(native, "_cache_key", None)
    digest = key_fn(native._content_hash(content), "README.md") if key_fn else native._content_hash(content)

    # Only the isolated database is opened. No real cache file is read or copied: cached rows hold
    # matched line text, which can include secrets.
    resolved = cpv_scan_cache._resolve_cache_path()
    assert resolved is not None, "the cache module must resolve a database path"
    assert resolved.resolve().parent == isolated, f"the cache resolves outside the isolated folder: {resolved}"
    # The FIRST candidate must itself be inside the isolated folder and writable, so that a write-time
    # fall-through to another candidate (the real user cache) cannot pass unseen.
    first = cpv_scan_cache._candidate_paths()[0]
    assert first.resolve().parent == isolated, f"the first cache candidate is outside the isolated folder: {first}"
    assert os.access(first.parent, os.W_OK), f"the first cache candidate is not writable: {first}"
    assert resolved == first, f"the resolver fell through from the first candidate {first} to {resolved}"
    conn = sqlite3.connect(str(resolved))
    try:
        rows = conn.execute("SELECT COUNT(*) FROM scan_cache WHERE content_hash = ?", (digest,)).fetchone()[0]
    finally:
        conn.close()
    assert rows >= 1, "the isolated cache must hold the canary row"
