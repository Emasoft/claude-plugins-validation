"""Issue #231 — the generated publish.py must pass the scanner that generated it.

The canonical ``publish.py`` installs trufflehog on demand and, on the
``go install`` fallback, used to prepend GOBIN to ``PATH``. CPV's own skillaudit
ENV_INJECTION rule flags a PATH mutation MAJOR (correctly: every later subprocess
resolves through it), so a freshly standardized plugin failed its own ``--strict``
gate. Canon now resolves the binary with ``shutil.which("trufflehog", path=_gobin)``
and calls it by that path.

Three layers, each two-sided:

* the GENERATED file, scanned by the REAL scanner, draws no ENV_INJECTION —
  and the pre-fix shape spliced into the same file still does (positive
  control: the scanner is not merely blind to this file);
* the MIGRATOR turns the pre-fix shape into bytes identical to canon, is
  idempotent, and leaves an unrecognised shape byte-identical while reporting it;
* the migrator runs on a plain ``--fix`` (driven, not grepped).
"""

from __future__ import annotations

import ast
import builtins
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402
import generate_plugin_repo as gen  # noqa: E402
import standardize_plugin as sp  # noqa: E402

# The pre-fix statement, assembled so this test file itself carries no line the
# ENV_INJECTION rule would match (it is a needle, not a mutation).
_PREPEND = 'os.environ["PATH"]' + ' = _gobin + os.pathsep + os.environ.get("PATH", "")'

# The block exactly as canon shipped it before #231 (frozen historical shape).
_OLD_BLOCK = (
    '    if not shutil.which("trufflehog"):\n'
    '        cprint(f"  {YELLOW}trufflehog missing — installing it as a pipeline dependency...{NC}")\n'
    "        # A stalled installer must land on the styled BLOCKED path below, not\n"
    "        # die with a raw TimeoutExpired traceback (audit row 16).\n"
    "        try:\n"
    '            if shutil.which("brew"):\n'
    '                subprocess.run(["brew", "install", "trufflehog"], timeout=900)\n'
    '            if not shutil.which("trufflehog") and shutil.which("go"):\n'
    "                subprocess.run(\n"
    '                    ["go", "install", "github.com/trufflesecurity/trufflehog/v3@latest"],\n'
    "                    timeout=900)\n"
    "                # `go install` drops the binary in GOBIN/GOPATH/bin, which is\n"
    "                # often not yet on PATH in this process.\n"
    '                _gobin = os.environ.get("GOBIN") or str(\n'
    '                    Path(os.environ.get("GOPATH") or (Path.home() / "go")) / "bin")\n'
    "                " + _PREPEND + "\n"
    "        except subprocess.TimeoutExpired:\n"
    '            cprint(f"  {YELLOW}The trufflehog installer timed out (>900s).{NC}")\n'
    "        except (OSError, subprocess.SubprocessError) as _exc:\n"
    '            cprint(f"  {YELLOW}The trufflehog installer failed to run: {_exc}{NC}")\n'
    '    if not shutil.which("trufflehog"):\n'
)
_OLD_ARGV = '["trufflehog", "filesystem", _sec_root,'
_NEW_ARGV = '[_trufflehog, "filesystem", _sec_root,'


def _canon() -> str:
    canon = sp._canonical_publish_py()
    assert canon is not None
    return canon


def _old_shape(canon: str) -> str:
    """Canon with the #231 block reverted to its pre-fix shape."""
    block = sp._slice_between(canon, sp._TRUFFLEHOG_NEW_START, sp._TRUFFLEHOG_BLOCK_END)
    assert block is not None and canon.count(_NEW_ARGV) == 1
    return canon.replace(block, _OLD_BLOCK, 1).replace(_NEW_ARGV, _OLD_ARGV, 1)


def _env_injection(text: str) -> list[dict[str, object]]:
    return [
        f
        for f in native.scan_content(text, "scripts/publish.py")
        if f.get("ruleId") == "ENV_INJECTION" and not f.get("suppressed")
    ]


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


# ── the generated file vs the REAL scanner ──────────────────────────────────


def test_generated_publish_py_draws_no_env_injection(tmp_path: Path) -> None:
    """A standard-profile plugin generated into tmp_path: its publish.py is clean."""
    params = gen.PluginParams(
        name="issue-231-sample", description="x", author="A", author_email="a@a.a",
        github_owner="Emasoft",
    )
    target = tmp_path / "issue-231-sample"
    target.mkdir()
    gen.generate_plugin_repo(target, params)
    text = (target / "scripts" / "publish.py").read_text(encoding="utf-8")
    assert "_gobin" in text, "fixture no longer covers the go-install fallback"
    assert _PREPEND not in text
    assert _env_injection(text) == []


def test_pre_fix_shape_still_fires_env_injection() -> None:
    """Positive control: the same scanner on the pre-fix shape still reports it."""
    hits = _env_injection(_old_shape(_canon()))
    assert len(hits) == 1
    assert "PATH" in str(hits[0].get("lineContent", ""))


def test_every_trufflehog_call_uses_the_resolved_path() -> None:
    """No later call may rely on PATH: the scan argv uses the resolved binary."""
    canon = _canon()
    body = canon[canon.index("def _secret_scan(") : canon.index("def _fork_parity_probe(")]
    assert '["trufflehog"' not in body
    assert _NEW_ARGV in body
    assert 'shutil.which("trufflehog", path=_gobin)' in body
    # brew / already-installed paths still resolve through plain PATH.
    assert '_trufflehog = _refuse_cwd_hit("trufflehog", shutil.which("trufflehog"))\n' in body
    assert '_trufflehog = _trufflehog or _refuse_cwd_hit("trufflehog", shutil.which("trufflehog"))' in body
    compile(canon, "publish.py", "exec")


# ── the migrator ────────────────────────────────────────────────────────────


def _write(root: Path, text: str) -> Path:
    publish = root / "scripts" / "publish.py"
    publish.parent.mkdir(parents=True, exist_ok=True)
    publish.write_text(text, encoding="utf-8")
    return publish


def test_migrated_output_is_byte_identical_to_canon(tmp_path: Path) -> None:
    canon = _canon()
    publish = _write(tmp_path, _old_shape(canon))
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path)
    assert len(notes) == 1 and "#231" in notes[0]
    migrated = publish.read_text(encoding="utf-8")
    assert migrated == canon
    assert _env_injection(migrated) == []


def test_migration_is_idempotent(tmp_path: Path) -> None:
    publish = _write(tmp_path, _old_shape(_canon()))
    sp.migrate_publish_py_trufflehog_path(tmp_path)
    once = publish.read_bytes()
    assert sp.migrate_publish_py_trufflehog_path(tmp_path) == []
    assert publish.read_bytes() == once


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    old = _old_shape(_canon())
    publish = _write(tmp_path, old)
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path, dry_run=True)
    assert notes and notes[0].startswith("[dry-run]")
    assert publish.read_text(encoding="utf-8") == old


def test_unrecognised_shape_is_left_byte_identical_and_reported(tmp_path: Path) -> None:
    """A hand-written prepend outside the canon block: untouched, and said so."""
    text = (
        "import os\nimport shutil\n\n"
        "def install() -> None:\n"
        '    _gobin = "/opt/go/bin"\n'
        "    " + _PREPEND + "\n"
    )
    publish = _write(tmp_path, text)
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path)
    assert len(notes) == 1 and "NOT migrated" in notes[0]
    assert publish.read_text(encoding="utf-8") == text


def test_old_block_without_the_argv_anchor_is_not_half_migrated(tmp_path: Path) -> None:
    """All-or-nothing: the block alone would leave `_trufflehog` unused."""
    text = _old_shape(_canon()).replace(_OLD_ARGV, '["trufflehog",  "filesystem", _sec_root,', 1)
    publish = _write(tmp_path, text)
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path)
    assert len(notes) == 1 and "NOT migrated" in notes[0]
    assert publish.read_text(encoding="utf-8") == text


def test_file_without_the_prepend_is_silent(tmp_path: Path) -> None:
    text = "print('hello')\n"
    publish = _write(tmp_path, text)
    assert sp.migrate_publish_py_trufflehog_path(tmp_path) == []
    assert publish.read_text(encoding="utf-8") == text


def test_no_publish_py_is_silent(tmp_path: Path) -> None:
    assert sp.migrate_publish_py_trufflehog_path(tmp_path) == []


# ── an older publish.py has no `_refuse_cwd_hit`: the lifted block must not NameError ──


_OLD_EXE_RETURN = "return _refuse_cwd_hit(name, shutil.which(name), strict=True) or name"


def _pre_guard_shape(canon: str) -> str:
    """The pre-fix shape of a publish.py older than the Windows cwd guard."""
    defs = sp._canon_refuse_cwd_hit_defs(canon)
    assert defs is not None and canon.count(defs) == 1 and canon.count(_OLD_EXE_RETURN) == 1
    text = _old_shape(canon).replace(defs, "", 1).replace(_OLD_EXE_RETURN, "return shutil.which(name) or name", 1)
    assert "def _refuse_cwd_hit(" not in text and "_REQUIRED_TOOLS" not in text
    return text


def _undefined_names_in_refuse_cwd_hit(text: str) -> set[str]:
    """Names `_refuse_cwd_hit` reads that the module (or builtins) does not define."""
    tree = ast.parse(text)
    defined: set[str] = set(dir(builtins))
    func = None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            defined.add(node.name)
            if node.name == "_refuse_cwd_hit":
                func = node
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            defined.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.Assign):
            defined.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    assert func is not None, "_refuse_cwd_hit is not defined"
    local = {a.arg for a in (*func.args.args, *func.args.kwonlyargs)}
    used = {n.id for n in ast.walk(func) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    return used - defined - local


def test_older_publish_py_without_the_guard_helper_gets_it(tmp_path: Path) -> None:
    old = _pre_guard_shape(_canon())
    publish = _write(tmp_path, old)
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path)
    assert len(notes) == 1 and "#231" in notes[0]
    new = publish.read_text(encoding="utf-8")
    compile(new, "p", "exec")
    assert new.count("def _refuse_cwd_hit(") == 1 and new.count("_REQUIRED_TOOLS = ") == 1
    assert new.index("def _refuse_cwd_hit(") < new.index("\ndef run(")
    assert _undefined_names_in_refuse_cwd_hit(new) == set()
    assert _env_injection(new) == []


def test_publish_py_already_holding_the_helper_is_not_given_a_second_copy(tmp_path: Path) -> None:
    publish = _write(tmp_path, _old_shape(_canon()))
    sp.migrate_publish_py_trufflehog_path(tmp_path)
    new = publish.read_text(encoding="utf-8")
    assert new.count("def _refuse_cwd_hit(") == 1 and new.count("_REQUIRED_TOOLS = ") == 1


def test_older_publish_py_without_run_is_left_byte_identical_with_a_note(tmp_path: Path) -> None:
    text = _pre_guard_shape(_canon()).replace("def run(", "def _run_renamed(", 1)
    assert "\ndef run(" not in text
    publish = _write(tmp_path, text)
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path)
    assert len(notes) == 1 and "_refuse_cwd_hit" in notes[0] and "--force-templates" in notes[0]
    assert publish.read_bytes() == text.encode("utf-8")


_PRE_EXE_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "publish_py_pre_exe"
# Real renders of generate_plugin_repo.gen_publish_py at two commits, one per profile, stored as
# `.py.txt` so neither CPV's own self-scan (they hold the GOBIN PATH prepend, an ENV_INJECTION
# MAJOR) nor UBS/ruff/mypy treats them as project code. Named by source commit.
_PRE_EXE_NAMES = [
    "publish_42a956e9_standard.py.txt",
    "publish_2b812e59_standard.py.txt",
    "publish_42a956e9_submodule.py.txt",
    "publish_2b812e59_submodule.py.txt",
]


def _ruff_argv() -> list[str]:
    """ruff as a module of this interpreter when installed, else the one on PATH; never skipped."""
    if importlib.util.find_spec("ruff") is not None:
        return [sys.executable, "-m", "ruff"]
    exe = shutil.which("ruff")
    if exe:
        return [exe]
    pytest.fail("ruff is required for this test: install it (e.g. `uv sync` / `pip install ruff`)")


def _assert_no_undefined_or_redefined_names(publish: Path) -> None:
    proc = subprocess.run(
        [*_ruff_argv(), "check", "--select", "F821,F811", "--no-cache", str(publish)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize("fixture", _PRE_EXE_NAMES)
def test_real_pre_exe_publish_py_is_migrated(tmp_path: Path, fixture: str) -> None:
    """Real renders (no `def _exe(`, exactly one `def run(`) are migrated, not refused."""
    old = (_PRE_EXE_FIXTURES / fixture).read_text(encoding="utf-8")
    assert "\ndef _exe(" not in old and old.count("\ndef run(") == 1
    assert "_gobin + os.pathsep" in old, "fixture no longer carries the pre-fix PATH prepend"
    publish = _write(tmp_path, old)
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path)
    assert len(notes) == 1 and "#231" in notes[0]
    new = publish.read_text(encoding="utf-8")
    compile(new, "p", "exec")
    assert new.count("def _refuse_cwd_hit(") == 1 and new.count("\ndef _exe(") == 1
    assert new.index("def _refuse_cwd_hit(") < new.index("\ndef run(")
    assert "_gobin + os.pathsep" not in new
    assert _env_injection(new) == []
    _assert_no_undefined_or_redefined_names(publish)


@pytest.mark.parametrize("fixture", _PRE_EXE_NAMES)
def test_pre_exe_publish_py_already_holding_the_helper_gets_only_exe(tmp_path: Path, fixture: str) -> None:
    """Has `_refuse_cwd_hit` but no `_exe`: exactly one of each after migration, no F821."""
    old = (_PRE_EXE_FIXTURES / fixture).read_text(encoding="utf-8")
    defs = sp._canon_refuse_cwd_hit_defs(_canon())
    assert defs is not None
    old = old.replace("\ndef run(", "\n" + defs + "def run(", 1)
    assert old.count("def _refuse_cwd_hit(") == 1 and "\ndef _exe(" not in old
    publish = _write(tmp_path, old)
    notes = sp.migrate_publish_py_trufflehog_path(tmp_path)
    assert len(notes) == 1 and "#231" in notes[0]
    new = publish.read_text(encoding="utf-8")
    compile(new, "p", "exec")
    assert new.count("def _refuse_cwd_hit(") == 1 and new.count("\ndef _exe(") == 1
    assert new.count("_REQUIRED_TOOLS = ") == 1
    assert "def _resolve_argv0(" not in new
    assert _env_injection(new) == []
    _assert_no_undefined_or_redefined_names(publish)


def test_plain_fix_path_runs_the_migrator(tmp_path: Path) -> None:
    """Driven through fix_missing_files WITHOUT --force-templates.

    One MISSING file is reported so the call reaches the migrator block:
    fix_missing_files returns early when nothing is missing, which skips EVERY
    publish.py migrator, not just this one (pre-existing; reported separately).
    """
    publish = _write(tmp_path, _old_shape(_canon()))
    manifest = tmp_path / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir()
    manifest.write_text(
        '{"name": "issue-231-sample", "version": "0.1.0", "description": "x",'
        ' "author": {"name": "A"}}',
        encoding="utf-8",
    )
    missing = [sp.AuditItem("files", "cliff.toml", "MISSING", "absent")]
    sp.fix_missing_files(tmp_path, results=missing, force_templates=False)
    migrated = publish.read_text(encoding="utf-8")
    assert _PREPEND not in migrated
    assert _NEW_ARGV in migrated
