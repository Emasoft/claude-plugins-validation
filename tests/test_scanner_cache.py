"""Phase D regression tests: content-hash scanner result cache.

These tests pin the contract of ``cpv_scanner_cache.ScannerCache``:

  - ``get`` returns ``None`` on miss.
  - ``put`` then ``get`` round-trips the result dict byte-identically.
  - File-content drift, args-hash drift, scanner-version drift each
    invalidate the entry independently (no hidden coupling between
    the three).
  - ``invalidate_older_than`` removes stale entries by mtime cutoff.
  - Atomic writes survive a "crash mid-write" simulation: a partially-
    written tmp file does NOT cause subsequent ``get`` calls to crash
    or return stale content.
  - Concurrent writes from N threads to N distinct keys all land
    cleanly (none lost, none corrupted).

All tests use a per-test ``tmp_path`` cache dir so the user's real
``~/.cache/cpv/scanner-results`` is never touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

# tests/conftest.py adds scripts/ to sys.path; defensive duplicate so
# the file works when collected in isolation.
scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_scanner_cache  # noqa: E402
from cpv_scanner_cache import (  # noqa: E402
    CacheKey,
    ScannerCache,
    get_scanner_version,
    reset_version_cache,
    sha256_of_args,
    sha256_of_file,
    tree_merkle,
    version_probe_failure,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_key(
    *,
    target: str = "/abs/path/to/file.py",
    content: str = "a" * 64,
    scanner: str = "ruff",
    version: str = "ruff 0.6.0",
    args_hash: str = "x" * 64,
) -> CacheKey:
    """Build a CacheKey with sensible defaults for tests that don't
    care about every field. Each test that varies a field passes the
    new value explicitly so the diff against the default is visible.
    """
    return CacheKey(
        target_id=target,
        content_sha256=content,
        scanner_name=scanner,
        scanner_version=version,
        args_hash=args_hash,
    )


# ---------------------------------------------------------------------------
# 1. miss
# ---------------------------------------------------------------------------


def test_get_returns_none_on_miss(tmp_path: Path) -> None:
    """Empty cache + any key → ``get`` returns None."""
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")
    key = _make_key()
    assert cache.get(key) is None


# ---------------------------------------------------------------------------
# 2. round-trip
# ---------------------------------------------------------------------------


def test_put_then_get_roundtrip(tmp_path: Path) -> None:
    """Put a result, get returns it byte-identically (modulo dict ordering).

    Uses a moderately complex result with nested structures so we
    catch any silent flattening done by the JSON serialiser.
    """
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")
    key = _make_key()
    result = {
        "findings": [
            {"rule": "E501", "line": 42, "msg": "line too long"},
            {"rule": "F401", "line": 10, "msg": "unused import"},
        ],
        "passed": False,
        "ts": 1700000000.0,
    }
    cache.put(key, result)

    got = cache.get(key)
    assert got == result, "round-trip lost information"


# ---------------------------------------------------------------------------
# 3. content drift
# ---------------------------------------------------------------------------


def test_get_returns_none_on_file_change(tmp_path: Path) -> None:
    """Bumping ``content_sha256`` (file edit) → cache miss for new key,
    cache hit for original key still works.
    """
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")
    key_orig = _make_key(content="a" * 64)
    key_drifted = _make_key(content="b" * 64)
    cache.put(key_orig, {"findings": []})

    # Original still hits — content didn't change.
    assert cache.get(key_orig) == {"findings": []}
    # Drifted content → miss (no entry was written under that key).
    assert cache.get(key_drifted) is None


# ---------------------------------------------------------------------------
# 4. args drift
# ---------------------------------------------------------------------------


def test_get_returns_none_on_args_change(tmp_path: Path) -> None:
    """Different ``args_hash`` (e.g. flag flipped) → miss."""
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")
    key_a = _make_key(args_hash="a" * 64)
    key_b = _make_key(args_hash="b" * 64)
    cache.put(key_a, {"findings": ["x"]})

    assert cache.get(key_a) == {"findings": ["x"]}
    assert cache.get(key_b) is None


# ---------------------------------------------------------------------------
# 5. scanner-version drift
# ---------------------------------------------------------------------------


def test_get_returns_none_on_scanner_version_change(tmp_path: Path) -> None:
    """Bumping the scanner version (e.g. ruff 0.6 → 0.7) → miss for the
    new version. Prior version's entry is untouched (and still hits if
    we ever rolled back).
    """
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")
    key_v060 = _make_key(version="ruff 0.6.0")
    key_v070 = _make_key(version="ruff 0.7.0")
    cache.put(key_v060, {"findings": []})

    assert cache.get(key_v060) == {"findings": []}
    assert cache.get(key_v070) is None


# ---------------------------------------------------------------------------
# 6. invalidate_older_than
# ---------------------------------------------------------------------------


def test_invalidate_older_than_removes_stale(tmp_path: Path) -> None:
    """Backdate a cache file's mtime past the cutoff and verify
    ``invalidate_older_than(30)`` removes it. Fresh entries survive.
    """
    cache_dir = tmp_path / "scanner-cache"
    cache = ScannerCache(cache_dir=cache_dir, ttl_days=999)  # disable TTL gate inside get()
    fresh_key = _make_key(target="/fresh.py", content="f" * 64)
    stale_key = _make_key(target="/stale.py", content="s" * 64)

    cache.put(fresh_key, {"findings": []})
    cache.put(stale_key, {"findings": []})

    # Backdate stale entry's mtime to 60 days ago.
    stale_path = cache_dir / stale_key.to_cache_filename()
    sixty_days_ago = time.time() - (60 * 86_400)
    import os as _os

    _os.utime(stale_path, (sixty_days_ago, sixty_days_ago))

    removed = cache.invalidate_older_than(days=30)
    assert removed == 1, f"expected 1 stale entry removed, got {removed}"
    assert cache.get(fresh_key) == {"findings": []}, "fresh entry got swept"
    # Stale entry's file is gone — get() returns None (not a stored value).
    assert not stale_path.exists()


# ---------------------------------------------------------------------------
# 7. atomic-write — partial tmp file is not consumed by readers
# ---------------------------------------------------------------------------


def test_atomic_write_no_partial_on_crash(tmp_path: Path) -> None:
    """Simulate a crash by leaving a half-written tmp file in the cache
    directory and confirming ``get`` does NOT return that partial
    content.

    This pins the invariant that final cache filenames are reached only
    via ``os.replace`` (atomic), never via "write directly to the
    canonical name and pray".
    """
    cache_dir = tmp_path / "scanner-cache"
    cache = ScannerCache(cache_dir=cache_dir)
    key = _make_key()

    # Drop a half-baked tmp file alongside future cache entries.
    # Atomic-write semantics guarantee this file's name never matches
    # what get() looks for; even if it did, the JSON would not parse.
    cache_dir.mkdir(parents=True, exist_ok=True)
    partial = cache_dir / ".cpv-tmp-fake.json"
    partial.write_text('{"key": {"target_id":', encoding="utf-8")  # truncated JSON

    # get() should treat the absent canonical filename as a miss —
    # it MUST NOT scan the tmp file and return its half-parsed body.
    assert cache.get(key) is None

    # Now also verify a corrupted canonical-name file is treated as a
    # miss instead of crashing the caller. Compute the filename, write
    # garbage to it, then call get() — it should return None.
    canonical = cache_dir / key.to_cache_filename()
    canonical.write_text("not-json-at-all", encoding="utf-8")
    assert cache.get(key) is None


# ---------------------------------------------------------------------------
# 8. concurrent writes
# ---------------------------------------------------------------------------


def test_concurrent_writes_safe(tmp_path: Path) -> None:
    """8 threads writing to 8 distinct keys → all 8 entries readable
    after the threads join. None should be missing or corrupted.

    This guards Phase B + Phase D concurrency: linters run inside a
    ThreadPoolExecutor, each may call ``cache.put()`` from its own
    worker thread. Atomic ``os.replace`` keeps the cache consistent
    even under that contention.
    """
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")

    def worker(idx: int) -> None:
        # Each thread uses a distinct content hash, so each lands on
        # a distinct cache filename. Writers do NOT contend on the
        # same canonical name — but they DO contend on the same
        # tempfile.mkstemp directory, which is the contention path
        # this test pins.
        key = _make_key(
            target=f"/abs/path/to/file_{idx}.py",
            content=f"{idx:064x}",
        )
        cache.put(key, {"findings": [f"finding_from_thread_{idx}"]})

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # All 8 entries should now read back cleanly.
    for i in range(8):
        key = _make_key(
            target=f"/abs/path/to/file_{i}.py",
            content=f"{i:064x}",
        )
        got = cache.get(key)
        assert got == {"findings": [f"finding_from_thread_{i}"]}, (
            f"entry {i} missing or corrupted after concurrent writes: got {got!r}"
        )


# ---------------------------------------------------------------------------
# Bonus structural tests
# ---------------------------------------------------------------------------


def test_to_cache_filename_is_deterministic_and_safe() -> None:
    """Same key → same filename across calls; weird scanner names
    can't escape the cache directory (no path traversal).
    """
    k1 = _make_key()
    k2 = _make_key()
    assert k1.to_cache_filename() == k2.to_cache_filename()

    # Filename must not contain path separators or NUL.
    name = k1.to_cache_filename()
    assert "/" not in name
    assert "\\" not in name
    assert "\x00" not in name

    # A scanner name that tries to escape via "../" is sanitised.
    evil = CacheKey(
        target_id="t",
        content_sha256="c",
        scanner_name="../../../etc/passwd",
        scanner_version="v",
        args_hash="a",
    )
    evil_name = evil.to_cache_filename()
    assert "../" not in evil_name and "/" not in evil_name


def test_sha256_of_file_streams_correctly(tmp_path: Path) -> None:
    """Sanity-check: sha256_of_file produces the same digest as a
    one-shot hash of the same content.
    """
    import hashlib as _h

    body = b"hello world\n" * 1000
    p = tmp_path / "f.txt"
    p.write_bytes(body)
    assert sha256_of_file(p) == _h.sha256(body).hexdigest()


def test_sha256_of_args_is_order_sensitive() -> None:
    """The CLI argv order matters (semgrep ``--config p/security
    --config p/secrets`` is NOT the same as ``--config p/secrets
    --config p/security``), so sha256_of_args MUST NOT sort.
    """
    a = sha256_of_args(["--x", "1", "--y", "2"])
    b = sha256_of_args(["--y", "2", "--x", "1"])
    assert a != b


def test_tree_merkle_is_order_independent(tmp_path: Path) -> None:
    """Same files, different traversal orders → same merkle.

    Tree-level scanners feed file lists in indeterminate orders
    (filesystem walk, glob, etc.), so the merkle MUST be sorted
    internally so two callers with the same content always get the
    same key.
    """
    f1 = tmp_path / "a.py"
    f1.write_text("alpha", encoding="utf-8")
    f2 = tmp_path / "b.py"
    f2.write_text("bravo", encoding="utf-8")
    f3 = tmp_path / "c.py"
    f3.write_text("charlie", encoding="utf-8")

    m1 = tree_merkle([f1, f2, f3], base=tmp_path)
    m2 = tree_merkle([f3, f1, f2], base=tmp_path)
    m3 = tree_merkle([f2, f3, f1], base=tmp_path)
    assert m1 == m2 == m3

    # A content drift in any single file changes the merkle.
    f2.write_text("BRAVO", encoding="utf-8")
    m4 = tree_merkle([f1, f2, f3], base=tmp_path)
    assert m4 != m1


def test_corrupted_cache_entry_is_treated_as_miss(tmp_path: Path) -> None:
    """If the JSON body's ``key`` field doesn't match the requested
    key (digest collision in the worst case), get() returns None
    instead of yielding the wrong result.
    """
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")
    key = _make_key()
    # Manually drop a file at the canonical name with a body whose
    # stored "key" is a different CacheKey.
    canonical = cache.cache_dir / key.to_cache_filename()
    other_key_dict = {
        "target_id": "different",
        "content_sha256": "different",
        "scanner_name": "different",
        "scanner_version": "different",
        "args_hash": "different",
    }
    canonical.write_text(
        json.dumps({"key": other_key_dict, "result": {"findings": ["wrong"]}, "ts": 0}),
        encoding="utf-8",
    )
    assert cache.get(key) is None


def test_clear_drops_every_entry(tmp_path: Path) -> None:
    """``clear()`` is a test/debug helper — wipes every cache entry."""
    cache = ScannerCache(cache_dir=tmp_path / "scanner-cache")
    for i in range(5):
        cache.put(_make_key(content=f"{i:064x}"), {"findings": [i]})
    assert cache.clear() == 5
    # Subsequent get on any of those keys is a miss.
    assert cache.get(_make_key(content="0" * 64)) is None
def test_sandboxed_version_probe_matches_the_plain_probe(tmp_path: Path) -> None:
    """TRDD-Y633WUHQ B3: the sandboxed probe must report the SAME version as a plain ``<tool> --version``.

    WHY: the version is part of the lint cache key. If the sandbox refuses the spawn (a ``--version`` missing
    from the allowlist, or the R1 sys.prefix refusal when CPV checks its own checkout), the probe degrades to
    "unknown" and the cache key silently loses the scanner version - a stale result could then survive an
    upgrade. Each installed measured tool must therefore be spawnable with ``--version`` inside the sandbox.
    """
    import cpv_lint_sandbox as lint_sandbox

    checked = 0
    for tool in sorted(lint_sandbox.TOOL_POLICY):
        if not lint_sandbox.TOOL_POLICY[tool].measured or shutil.which(tool) is None:
            continue
        reset_version_cache()
        plain = get_scanner_version(tool)
        if plain == "unknown":
            reset_version_cache()
            continue
        # A timeout, also on the second try of the probe, fails the test: the plain probe has just answered, so a
        # sandbox that hangs the tool must not pass here.
        reset_version_cache()
        sandboxed = get_scanner_version(tool, tmp_path)
        why = version_probe_failure(tool)
        reset_version_cache()
        checked += 1
        assert sandboxed == plain, f"{tool}: sandboxed probe {sandboxed!r} ({why}) != plain {plain!r}"
    assert checked >= 1, "no measured tool was installed, so the probe was not exercised"


# ---------------------------------------------------------------- a version that could not be read (TRDD-DRUU15TG)


def _fake_tool(folder: Path, body: str) -> None:
    folder.mkdir(exist_ok=True)
    tool = folder / "cpv-fake-tool"
    tool.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    tool.chmod(0o755)


@pytest.fixture
def fake_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    reset_version_cache()
    yield tmp_path / "bin"
    reset_version_cache()


@pytest.mark.skipif(sys.platform == "win32", reason="the fake tool is a shell script")
def test_the_version_is_the_line_that_holds_a_number(fake_bin: Path) -> None:
    """shellcheck prints its title first, the same in every release: an upgrade must change the version."""
    seen = []
    for number in ("0.10.0", "0.11.0"):
        _fake_tool(fake_bin, f"echo 'Fake - analysis tool'\necho 'version: {number}'\n")
        reset_version_cache()
        seen.append(get_scanner_version("cpv-fake-tool"))
        assert version_probe_failure("cpv-fake-tool") is None
    assert seen == ["version: 0.10.0", "version: 0.11.0"]


@pytest.mark.skipif(sys.platform == "win32", reason="the fake tool is a shell script")
@pytest.mark.parametrize(
    ("body", "reason"),
    [("echo 'broken 1.2.3'\nexit 3\n", "exit code 3"), ("echo 'no number here'\n", "no version number"), ("", "no version number")],
    ids=["non-zero-exit", "no-number", "no-output"],
)
def test_a_version_that_cannot_be_read_keeps_its_reason(fake_bin: Path, body: str, reason: str) -> None:
    _fake_tool(fake_bin, body)
    assert get_scanner_version("cpv-fake-tool") == "unknown"
    assert reason in (version_probe_failure("cpv-fake-tool") or "")


@pytest.mark.parametrize(("code", "why"), [("tool-not-found", None), ("spawn-failed", "spawn-failed")])
def test_a_linter_off_the_path_is_judged_by_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, why: str | None
) -> None:
    """A linter that is not on PATH can still run through uvx; then an unread version is a failure too."""
    import cpv_lint_sandbox as lint_sandbox

    reset_version_cache()
    monkeypatch.setattr(cpv_scanner_cache, "safe_which", lambda _name: None)
    row = lint_sandbox.SandboxRow("WARNING", code, "x", None, "yamllint")
    monkeypatch.setattr(lint_sandbox, "run_tool", lambda *a, **k: lint_sandbox.ToolResult("yamllint", None, rows=[row]))
    assert get_scanner_version("yamllint", tmp_path) == "unknown"
    assert version_probe_failure("yamllint") == why
    reset_version_cache()


def test_a_missing_tool_is_unknown_without_a_failure() -> None:
    reset_version_cache()
    assert get_scanner_version("cpv-no-such-tool") == "unknown"
    assert version_probe_failure("cpv-no-such-tool") is None


@pytest.mark.parametrize("probe", ["plain", "sandboxed"])
def test_a_slow_version_probe_says_timed_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: str) -> None:
    import cpv_lint_sandbox as lint_sandbox

    reset_version_cache()
    monkeypatch.setattr(cpv_scanner_cache, "safe_which", lambda _name: "/usr/bin/yamllint")
    if probe == "plain":
        def slow(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        monkeypatch.setattr(cpv_scanner_cache.subprocess, "run", slow)
        assert get_scanner_version("yamllint") == "unknown"
    else:
        row = lint_sandbox.SandboxRow("MAJOR", "timed-out", "slow", None, "yamllint")
        cut = lint_sandbox.ToolResult("yamllint", None, stdout="yamllint 9.9", rows=[row])
        monkeypatch.setattr(lint_sandbox, "run_tool", lambda *a, **k: cut)
        assert get_scanner_version("yamllint", tmp_path) == "unknown"
    assert version_probe_failure("yamllint") == "timed-out"
    reset_version_cache()


@pytest.mark.parametrize(("lang", "tool"), [("yaml", "yamllint"), ("javascript", "eslint"), ("javascript", "oxlint")])
def test_a_lint_result_has_no_cache_key_without_a_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lang: str, tool: str
) -> None:
    import cpv_lint_engine as engine

    source = tmp_path / "a.txt"
    source.write_text("x\n", encoding="utf-8")
    versions = {"yamllint": "yamllint 1.0", "eslint": "v1.0", "oxlint": "Version: 1.0"}
    monkeypatch.setattr(cpv_scanner_cache, "_VERSION_CACHE", dict(versions))
    monkeypatch.setattr(cpv_scanner_cache, "_VERSION_FAILURES", {})
    assert engine._build_cache_key(lang, [source], tmp_path, strict_missing_tools=True) is not None
    assert engine._unread_versions(lang) == []
    monkeypatch.setattr(cpv_scanner_cache, "_VERSION_CACHE", {**versions, tool: "unknown"})
    monkeypatch.setattr(cpv_scanner_cache, "_VERSION_FAILURES", {tool: "timed-out"})
    assert engine._build_cache_key(lang, [source], tmp_path, strict_missing_tools=True) is None
    assert [tool in line and "timed-out" in line for line in engine._unread_versions(lang)] == [True]


@pytest.mark.parametrize(("why", "scans"), [(None, 1), ("timed-out", 2)], ids=["version-read", "version-not-read"])
def test_a_security_scanner_is_cached_only_with_a_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str | None, scans: int
) -> None:
    import validate_security as security

    plugin = tmp_path / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text("{\"name\": \"p\"}", encoding="utf-8")
    ran = []
    # Only tirith is "installed", and it is this stand-in: no external scanner runs.
    monkeypatch.setattr(security, "safe_which", lambda name: "/usr/bin/tirith" if name == "tirith" else None)
    monkeypatch.setattr(security, "check_tirith_scanner", lambda *_a: ran.append(1) or 0)
    monkeypatch.setattr(security, "get_scanner_version", lambda _name: "unknown" if why else "tirith 1.0")
    monkeypatch.setattr(security, "version_probe_failure", lambda _name: why)
    cache = ScannerCache(cache_dir=tmp_path / "cache")
    for _ in range(2):
        report = security.validate_security(plugin, enable_trufflehog=False, enable_semgrep=False, cache=cache)
        assert any("tirith could not be read" in r.message for r in report.results) is (why is not None)
    assert len(ran) == scans


@pytest.mark.parametrize("probe", ["plain", "sandboxed"])
def test_a_version_probe_that_is_slow_once_gets_a_longer_second_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    """TRDD-OBRZIX4F: on a busy host the note about an unread version came and went between two equal scans."""
    import cpv_lint_sandbox as lint_sandbox

    deadlines: list[float] = []
    reset_version_cache()
    monkeypatch.setattr(cpv_scanner_cache, "safe_which", lambda _name: "/usr/bin/yamllint")

    def plain(argv, **kwargs):
        deadlines.append(kwargs["timeout"])
        if len(deadlines) == 1:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "yamllint 1.38.0\n", "")

    def sandboxed(*_a, **kwargs):
        deadlines.append(kwargs["timeout"])
        if len(deadlines) == 1:
            row = lint_sandbox.SandboxRow("MINOR", "timed-out", "slow", None, "yamllint")
            return lint_sandbox.ToolResult("yamllint", None, rows=[row])
        return lint_sandbox.ToolResult("yamllint", 0, stdout="yamllint 1.38.0\n")

    if probe == "plain":
        monkeypatch.setattr(cpv_scanner_cache.subprocess, "run", plain)
        assert get_scanner_version("yamllint") == "yamllint 1.38.0"
    else:
        monkeypatch.setattr(lint_sandbox, "run_tool", sandboxed)
        assert get_scanner_version("yamllint", tmp_path) == "yamllint 1.38.0"
    assert version_probe_failure("yamllint") is None
    assert deadlines == [10.0, 30.0]
    reset_version_cache()
