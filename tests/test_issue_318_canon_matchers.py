"""Issue #318 item 1: the canon pre-push hook and publish.py must not raise ENV_INJECTION / TOOL_SHADOW.

Two-sided through the real scanner: the benign line is cleared, every attack shape near it
still fires at the catalog severity. No file name, marker or comment takes part in the result.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cpv_skillaudit_native import scan_content  # noqa: E402
from generate_plugin_repo import gen_pre_push_hook, gen_publish_py  # noqa: E402
from standardize_plugin import _params_from_manifest  # noqa: E402

HOOK_PATH = "git-hooks/pre-push"
TAIL = "git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=10 ls-remote --end-of-options \"$t\" HEAD </dev/null 2>/dev/null"
GOOD = "GIT_SSH_COMMAND=\"ssh -o BatchMode=yes -o ConnectTimeout=5\""


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _severities(content: str, file_path: str, rule: str) -> list[str]:
    # Suppressed records are kept as "suppressed": a benign shape must not match, not be matched then dropped.
    return [
        "suppressed" if f.get("suppressed") else f["severity"]
        for f in scan_content(content, file_path)
        if f["ruleId"] == rule
    ]


def _sh(line: str) -> list[str]:
    return _severities("#!/bin/sh\nset -u\n" + line + "\n", HOOK_PATH, "ENV_INJECTION")


def _py(body: str) -> list[str]:
    return _severities("import urllib.request\n" + body + "\n", "scripts/x.py", "TOOL_SHADOW")


@pytest.mark.parametrize(
    "line",
    [
        f"\t\tls_out=\"$(GIT_TERMINAL_PROMPT=0 {GOOD} {TAIL})\"",
        f"\t\tct_out=\"$(GIT_TERMINAL_PROMPT=0 {GOOD} {TAIL})\" || return 1",
        f"{GOOD} git fetch origin",
        "GIT_SSH_COMMAND='ssh -o ServerAliveInterval=5 -o ServerAliveCountMax=2 -o ConnectionAttempts=1' git fetch origin",
    ],
)
def test_git_ssh_command_with_only_inert_options_is_not_env_injection(line: str) -> None:
    """A per-command GIT_SSH_COMMAND holding a closed literal of inert ssh options does not fire."""
    assert _sh(line) == []


@pytest.mark.parametrize(
    "value",
    [
        "\"ssh -o BatchMode=yes -o ProxyCommand=evil\"",
        "\"ssh -o BatchMode=yes -o LocalCommand=evil\"",
        "\"ssh -o BatchMode=yes -o PermitLocalCommand=yes\"",
        "\"ssh -o KnownHostsCommand=/tmp/x\"",
        "\"ssh -o StrictHostKeyChecking=no\"",
        "\"ssh -o BatchMode=yes -o UserKnownHostsFile=/dev/null\"",
        "\"ssh -o IdentityFile=/tmp/k\"",
        "\"ssh -F /tmp/cfg -o BatchMode=yes\"",
        "\"ssh -i /tmp/key\"",
        "\"ssh -E /tmp/log\"",
        "\"ssh -oProxyCommand=evil\"",
        "\"ssh -o BatchMode=/tmp/x\"",
        "\"ssh -o ConnectTimeout=5x\"",
        "\"ssh -o batchmode=yes evil\"",
        "\"/tmp/ssh -o BatchMode=yes\"",
        "\"./ssh -o BatchMode=yes\"",
        "\"sshx -o BatchMode=yes\"",
        "\"sh -c evil\"",
        "\"ssh -o BatchMode=yes; evil\"",
        "\"ssh -o BatchMode=yes | evil\"",
        "\"ssh -o BatchMode=yes && evil\"",
        "\"ssh -o BatchMode=yes $X\"",
        "\"ssh -o BatchMode=yes `evil`\"",
        "\"ssh -o BatchMode=yes \\\\\"",
        "\"ssh -o BatchMode=yes\"$X",
        "\"ssh -o BatchMode=yes\"'; evil'",
        "\"ssh -o BatchMode=yes",
        "\"ssh -o BatchMode=yes'",
        "ssh",
        "$X",
    ],
)
def test_any_other_git_ssh_command_value_still_fires(value: str) -> None:
    """Control: a value outside the closed grammar still fires at high."""
    assert _sh(f"GIT_SSH_COMMAND={value} git fetch origin") == ["high"]


@pytest.mark.parametrize(
    "line",
    [
        f"LD_PRELOAD=/tmp/x.so {GOOD} git fetch",
        f"{GOOD} LD_PRELOAD=/tmp/x.so git fetch",
        f"{GOOD} git fetch; export LD_PRELOAD=/tmp/x.so",
        f"PATH=/tmp/x:$PATH {GOOD} git fetch",
        f"PATH=\"$({GOOD} git fetch)\"",
        f"{GOOD} git fetch; PATH=/tmp/x",
        f"GIT_EXEC_PATH=/tmp/x {GOOD} git fetch",
        f"{GOOD} git --exec-path=/tmp/x fetch",
        f"{GOOD} git -c core.sshCommand=/tmp/x fetch",
        f"NODE_OPTIONS=\"--require /tmp/x.js\" {GOOD} git fetch",
        f"{GOOD} git fetch; NODE_OPTIONS=--require=/tmp/x.js node a",
        f"{GOOD} git fetch; GIT_SSH_COMMAND=/tmp/x git fetch",
        f"{GOOD} GIT_SSH_COMMAND=/tmp/x git fetch",
        f"GIT_SSH_COMMAND=/tmp/x git fetch; {GOOD} git fetch",
        f"PYTHONSTARTUP=/tmp/x {GOOD} git fetch",
        # not a per-command prefix of git: the value outlives the line
        f"export {GOOD}",
        GOOD,
        f"{GOOD}; git fetch",
        # line continuation can carry a prefix assignment from or to a neighbour line
        f"LD_PRELOAD=/tmp/x.so \\\n{GOOD} git fetch",
        f"{GOOD} git fetch \\\n  --upload-pack=/tmp/x",
        # an append is invisible to the catalog pattern: the literal is not the final value
        f"git() {{ GIT_SSH_COMMAND+=\" -o ProxyCommand=x\" command git \"$@\"; }}\n{GOOD} git fetch",
        f": \"${{GIT_SSH_COMMAND:=/tmp/x}}\"\n{GOOD} git fetch",
    ],
)
def test_other_hijack_on_the_line_still_fires(line: str) -> None:
    """Control: the inert value does not clear anything else done on the same line."""
    assert _sh(line) == ["high"]


@pytest.mark.parametrize("note", ["# cpv canon, generated file", "# nosec", "# GIT_SSH_COMMAND=\"ssh -o BatchMode=yes\" git"])
def test_comment_never_clears_env_injection(note: str) -> None:
    """Control: a comment next to a real hijack does not clear it."""
    assert _sh(f"GIT_SSH_COMMAND=/tmp/x git fetch {note}") == ["high"]


@pytest.mark.parametrize(
    "body",
    ["for h in (\n    urllib.request.ProxyHandler(),\n):\n    pass", "h = urllib.request.ProxyHandler()"],
)
def test_stdlib_proxyhandler_call_is_not_tool_shadow(body: str) -> None:
    """The exact argument-less call of the stdlib class does not fire."""
    assert _py(body) == []


@pytest.mark.parametrize(
    "body",
    [
        "proxyTool(x)",
        "proxy_handler(x)",
        # (a glued "class ToolProxyHandler" is in the .js test: in .py the older identifier-fragment rule clears it)
        "class ProxyHandler:\n    pass",
        "proxyHandler = x",
        "ProxyHandler()",
        "request.ProxyHandler()",
        "evil.urllib.request.ProxyHandler()",
        "urllib.request.proxyhandler()",
        # replacing the stdlib class is the attack itself
        "urllib.request.ProxyHandler = Evil",
        "del urllib.request.ProxyHandler",
        "class X(urllib.request.ProxyHandler):\n    pass",
        # an explicit proxy reroutes traffic
        "h = urllib.request.ProxyHandler({\"https\": \"http://10.1.1.1\"})",
        "h = urllib.request.ProxyHandler(**kw)",
        # a second hit on the line
        "h = urllib.request.ProxyHandler(); proxyTool(x)",
        "proxyTool(x); h = urllib.request.ProxyHandler()",
        "h = [urllib.request.ProxyHandler(), proxy_handler]",
        "h = urllib.request.ProxyHandler(); urllib.request.ProxyHandler = h",
        "h = urllib.request.ProxyHandler(); monkeypatch(x)",
        # not parseable: nothing is proven
        "h = urllib.request.ProxyHandler(\n",
    ],
)
def test_tool_shadow_shapes_still_fire(body: str) -> None:
    """Control: everything but that call still fires at high."""
    assert _py(body) == ["high"]


@pytest.mark.parametrize("line", ["class ToolProxyHandler {}", "toolProxy.handler = x;", "const proxyHandler = x;"])
def test_camelcase_shadow_shapes_still_fire_in_js(line: str) -> None:
    """Control: a proxy word glued inside a longer name still fires (no word boundary was added)."""
    assert _severities(line + "\n", "src/x.js", "TOOL_SHADOW") == ["high"]


def test_lone_carriage_return_does_not_shift_the_proof() -> None:
    """Control: ast ends a line at a lone CR, the scanner does not; a call with arguments still fires."""
    body = "x = 1\rurllib.request.ProxyHandler()\nurllib.request.ProxyHandler({\"https\": x})"
    assert _py(body) == ["high", "high"]


def test_rendered_canon_files_raise_neither_rule(tmp_path: Path) -> None:
    """The canon hook and publish.py, as rendered, hold no TOOL_SHADOW / ENV_INJECTION finding above INFO."""
    params = _params_from_manifest(
        {
            "name": "demo-plugin",
            "version": "0.1.0",
            "description": "demo",
            "author": {"name": "Tester", "email": "t@users.noreply.github.com"},
            "repository": "https://github.com/Emasoft/demo-plugin",
        }
    )
    rendered = {HOOK_PATH: gen_pre_push_hook(params), "scripts/publish.py": gen_publish_py(params)}
    # Anti-vacuity: the lines this test is about are really in the rendered files.
    assert GOOD in rendered[HOOK_PATH]
    assert "urllib.request.ProxyHandler()" in rendered["scripts/publish.py"]
    for rel, text in rendered.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        # Scanned under its plugin-relative path: tmp_path names the test, which is a test-file signal.
        found = scan_content(target.read_text(encoding="utf-8"), rel)
        # A suppressed record would also be a failure: the shape must not match at all.
        assert [(f["ruleId"], f["line"]) for f in found if f["ruleId"] in ("TOOL_SHADOW", "ENV_INJECTION")] == [], rel
