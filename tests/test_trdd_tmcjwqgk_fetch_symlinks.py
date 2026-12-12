"""TRDD-TMCJWQGK: the pre-install scan fails closed on a symlink that leaves the target.

WHY: `_fetch_target` copied a local plugin with `shutil.copytree(..., symlinks=False)`, which
FOLLOWS every symlink: a link to an outside file became a regular file holding the outside
content (measured with CPV 5.23.2: the scan summary was identical to a control plugin whose
file held the same text), and a link to / or a link loop copied a huge tree. A `git clone`
checks symlinks out as symlinks, so an escaping link sat in the sandbox for the scanner to
open. A pre-install scan of untrusted code must not read files outside the plugin, and the
escaping link is itself the finding, so the fetch raises RuntimeError (main() maps it to exit 2).

All fixtures live in tmp_path; nothing outside it is touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import cpv_pre_install_scan as scan  # noqa: E402

_MSG = "TRDD-TMCJWQGK"


def _plugin(tmp_path: Path) -> Path:
    plugin = tmp_path / "plugin"
    (plugin / "skills" / "x").mkdir(parents=True)
    (plugin / "skills" / "x" / "SKILL.md").write_text("# x\n")
    (plugin / "AGENTS.md").write_text("agents text\n")
    return plugin


def _sandbox(tmp_path: Path) -> Path:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    return sandbox


def _all_regular_file_text(root: Path) -> str:
    chunks: list[str] = []
    for dirpath, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            p = Path(dirpath) / name
            if not p.is_symlink():
                chunks.append(p.read_text(errors="replace"))
    return "\n".join(chunks)


def test_a_file_link_to_outside_file_raises_and_marker_not_copied(tmp_path: Path) -> None:
    marker = uuid.uuid4().hex
    outside = tmp_path / "outside.txt"
    outside.write_text(marker)
    plugin = _plugin(tmp_path)
    (plugin / "skills" / "x" / "notes.md").symlink_to(outside)
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG) as info:
        scan._fetch_target(str(plugin), sandbox)
    assert os.path.join("skills", "x", "notes.md") in str(info.value)
    assert marker not in _all_regular_file_text(sandbox)


def test_b_dir_link_to_outside_dir_raises(tmp_path: Path) -> None:
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    plugin = _plugin(tmp_path)
    (plugin / "linked").symlink_to(outside, target_is_directory=True)
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG):
        scan._fetch_target(str(plugin), sandbox)
    assert "secret" not in _all_regular_file_text(sandbox)


def _fetch_with_timeout(plugin: Path, sandbox: Path) -> BaseException | None:
    """Run the fetch in a thread; fail the test if it does not return within 10 s."""
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            scan._fetch_target(str(plugin), sandbox)
        except BaseException as exc:  # noqa: BLE001 - recorded and asserted by the caller
            outcome["exc"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive(), "fetch hung on a symlink loop"
    exc: BaseException | None = outcome.get("exc")
    return exc


def test_c1_file_link_loop_completes(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (plugin / "a").symlink_to("b")
    (plugin / "b").symlink_to("a")
    sandbox = _sandbox(tmp_path)
    assert _fetch_with_timeout(plugin, sandbox) is None
    assert (sandbox / "target" / "a").is_symlink()


def test_c2_dir_link_to_own_folder_raises(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (plugin / "self").symlink_to(".", target_is_directory=True)
    sandbox = _sandbox(tmp_path)
    exc = _fetch_with_timeout(plugin, sandbox)
    assert isinstance(exc, RuntimeError) and _MSG in str(exc), repr(exc)


def test_c3_dir_link_to_ancestor_raises(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (plugin / "skills" / "x" / "up").symlink_to("../..", target_is_directory=True)
    sandbox = _sandbox(tmp_path)
    exc = _fetch_with_timeout(plugin, sandbox)
    assert isinstance(exc, RuntimeError) and _MSG in str(exc), repr(exc)


def test_d_in_plugin_relative_link_stays_a_symlink(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (plugin / "CLAUDE.md").symlink_to("AGENTS.md")
    sandbox = _sandbox(tmp_path)
    root, _label = scan._fetch_target(str(plugin), sandbox)
    copied = root / "CLAUDE.md"
    assert copied.is_symlink()
    assert os.readlink(copied) == "AGENTS.md"


def test_e_dangling_absolute_link_raises(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (plugin / "dangling").symlink_to(tmp_path / "does-not-exist-" / "nowhere")
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG):
        scan._fetch_target(str(plugin), sandbox)


def test_f_git_clone_with_escaping_link_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        dest = Path(cmd[-1])
        (dest / ".git").mkdir(parents=True)
        (dest / "SKILL.md").write_text("# s\n")
        (dest / "esc.md").symlink_to(outside)
        (dest / "up.md").symlink_to("../../../../etc/hosts")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(scan.subprocess, "run", fake_run)
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG) as info:
        scan._fetch_target("https://github.com/owner/repo", sandbox)
    assert "esc.md" in str(info.value)
    assert "2 found" in str(info.value)


def test_g_plain_plugin_fetches_as_before(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    sandbox = _sandbox(tmp_path)
    root, label = scan._fetch_target(str(plugin), sandbox)
    assert root == sandbox / "target"
    assert label == str(plugin)
    assert (root / "skills" / "x" / "SKILL.md").read_text() == "# x\n"
    assert not (root / "AGENTS.md").is_symlink()


def test_h_absolute_link_into_the_plugin_is_refused(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (plugin / "abs.md").symlink_to(plugin / "AGENTS.md")
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG) as info:
        scan._fetch_target(str(plugin), sandbox)
    assert "abs.md" in str(info.value)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions and a non-root user",
)
def test_i_unlistable_directory_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plugin = _plugin(tmp_path)
    locked = plugin / "locked"
    locked.mkdir()
    os.chmod(locked, 0)
    try:
        with pytest.raises(PermissionError):
            scan._escaping_symlinks(plugin)
        assert scan.main([str(plugin)]) == 2
        assert "DO NOT INSTALL" in capsys.readouterr().err
    finally:
        os.chmod(locked, 0o755)


def test_j_main_prints_do_not_install_on_refusal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plugin = _plugin(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    (plugin / "notes.md").symlink_to(outside)
    rc = scan.main([str(plugin)])
    assert rc == 2
    captured = capsys.readouterr()
    assert "DO NOT INSTALL" in captured.err
    assert captured.out == ""


def test_k_hostile_link_name_is_escaped_in_the_error(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    plugin = _plugin(tmp_path)
    (plugin / "evil\x1b[2J.md").symlink_to(outside)
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG) as info:
        scan._fetch_target(str(plugin), sandbox)
    assert "\\x1b" in str(info.value)
    assert "\x1b" not in str(info.value)


def test_l_main_json_mode_prints_one_error_object(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    plugin = _plugin(tmp_path)
    (plugin / "notes.md").symlink_to(outside)
    rc = scan.main([str(plugin), "--json"])
    assert rc == 2
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["verdict"] == "ERROR"
    assert doc["advice"] == "DO NOT INSTALL"
    assert doc["kind"] is None
    assert doc["result"] is None
    assert "DO NOT INSTALL" in captured.err


def test_m_tar_member_link_above_the_returned_root_raises(tmp_path: Path) -> None:
    archive = tmp_path / "pkg.tar.gz"
    skill = tmp_path / "SKILL.md"
    skill.write_text("# s\n")
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(skill, arcname="pkg/SKILL.md")
        link = tarfile.TarInfo("pkg/up")
        link.type = tarfile.SYMTYPE
        link.linkname = ".."
        tf.addfile(link)
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG):
        scan._fetch_target(str(archive), sandbox)


def test_n_safe_text_escapes_controls_and_truncates() -> None:
    assert scan._safe_text("a\x1b[2Jb\x7fc\x9bd\x00", 200) == "a\\x1b[2Jb\\x7fc\\x9bd\\x00"
    assert scan._safe_text("x" * 10, 4) == "xxxx..."
    assert scan._safe_text("ok text", 200) == "ok text"


def test_o_bidi_override_in_link_name_is_escaped_in_the_error(tmp_path: Path) -> None:
    # chr() keeps the source file free of the raw bidi character (Trojan-Source shape).
    bidi = chr(0x202E)
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    plugin = _plugin(tmp_path)
    (plugin / f"evil{bidi}txt.md").symlink_to(outside)
    sandbox = _sandbox(tmp_path)
    with pytest.raises(RuntimeError, match=_MSG) as info:
        scan._fetch_target(str(plugin), sandbox)
    assert "\\u202e" in str(info.value)
    assert bidi not in str(info.value)


def test_p_mutual_directory_cycle_is_not_detected_and_is_copied_as_links(tmp_path: Path) -> None:
    # Documented limit (see the WHY in _escaping_symlinks): a/x -> ../b and b/y -> ../a stay
    # inside the plugin and are not refused; downstream walkers must not follow directory links.
    plugin = _plugin(tmp_path)
    (plugin / "a").mkdir()
    (plugin / "b").mkdir()
    (plugin / "a" / "x").symlink_to("../b", target_is_directory=True)
    (plugin / "b" / "y").symlink_to("../a", target_is_directory=True)
    sandbox = _sandbox(tmp_path)
    assert _fetch_with_timeout(plugin, sandbox) is None
    assert (sandbox / "target" / "a" / "x").is_symlink()
    assert (sandbox / "target" / "b" / "y").is_symlink()
