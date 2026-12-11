#!/usr/bin/env python3
"""TRDD-G3G5IISL (M3): the loader list of MOD-CAP-ENV-SET-LOADER held only PATH, PYTHONPATH, NODE_OPTIONS,
LD_* and DYLD_*. `$.env.set` sets a variable for Claude Code and every command and MCP server it starts
afterward (doc manage-mods-for-organizations), so the exec, MITM and endpoint variables the card lists
join the same MAJOR rule (widening is the stricter direction; main-agent default, re-askable)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_mod_capabilities import (  # noqa: E402
    RULE_ENV_LOADER,
    Finding,
    scan_mod_capabilities,
)

ADDED = [
    "BASH_ENV",
    "ENV",
    "ZDOTDIR",
    "PROMPT_COMMAND",
    "NODE_PATH",
    "GIT_SSH_COMMAND",
    "GIT_SSH",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_EXEC_PATH",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_COUNT",
    "PAGER",
    "GIT_PAGER",
    "EDITOR",
    "VISUAL",
    "PYTHONSTARTUP",
    "PYTHONHOME",
    "PERL5LIB",
    "PERL5OPT",
    "RUBYOPT",
    "RUBYLIB",
    "JAVA_TOOL_OPTIONS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_USE_BEDROCK",
    "http_proxy",
]
KEPT = ["PATH", "PYTHONPATH", "NODE_OPTIONS", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"]
NOT_LOADERS = ["NODE_ENV", "GIT_AUTHOR_NAME", "ENVIRONMENT", "MY_PAGER_WIDTH", "HOME_DIR", "CLAUDE_MOD_DEBUG"]


def scan(tmp_path: Path, name: str) -> list[Finding]:
    module = tmp_path / "hooks" / "register.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    body = f'on("session.start", async ($, e, next) => {{ $.env.set("{name}", "x"); return next(e) }})'
    module.write_text("export function register(on) {\n  " + body + "\n}\n", encoding="utf-8")
    return [f for f in scan_mod_capabilities(module, tmp_path) if f.rule == RULE_ENV_LOADER]


@pytest.mark.parametrize("name", ADDED + KEPT)
def test_loader_and_endpoint_variables_are_major(tmp_path: Path, name: str) -> None:
    found = scan(tmp_path, name)
    assert [f.severity for f in found] == ["major"]
    assert name in found[0].message


@pytest.mark.parametrize("name", NOT_LOADERS)
def test_other_variables_are_not_flagged(tmp_path: Path, name: str) -> None:
    assert scan(tmp_path, name) == []
