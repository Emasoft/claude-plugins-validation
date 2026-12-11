#!/usr/bin/env python3
"""Remote validation launcher — run any CPV script from GitHub without local interference.

This is the canonical entry point for running CPV validation remotely (from the
plugin cache, via uvx, or any other context where CPV scripts live outside the
target being validated).

It isolates the environment so that the target plugin's local files (pyproject.toml,
.mypy.ini, setup.cfg, stale copies of cpv_validation_common.py, etc.) cannot
interfere with CPV's own scripts — while still catching real errors like missing
imports that would break hooks and scripts at runtime.

Usage:
    # Short aliases:
    cpv-remote-validate plugin /path/to/target
    cpv-remote-validate skill /path/to/skill --strict
    cpv-remote-validate agent /path/to/plugin
    cpv-remote-validate hook /path/to/hooks.json
    cpv-remote-validate security /path/to/plugin
    cpv-remote-validate lint /path/to/plugin

    # Save report to a file:
    cpv-remote-validate plugin /path/to/target -o report.md

    # Full script names also work:
    cpv-remote-validate validate_plugin /path/to/target --verbose

    # From the CPV plugin cache:
    python3 "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" plugin /path/to/target

    # Via uvx from GitHub:
    uvx --from git+https://github.com/Emasoft/claude-plugins-validation --with pyyaml \\
        cpv-remote-validate plugin /path/to/target
"""

from __future__ import annotations

import argparse
import atexit
import os
import signal
import sys
import tempfile
from pathlib import Path

# ── Environment isolation (runs at import time) ──────────────────────────

# CPV's scripts directory (where this file lives)
_cpv_scripts_dir = os.path.dirname(os.path.abspath(__file__))

# 1. Ensure CPV's scripts dir is FIRST on sys.path.
# Purge ALL occurrences (list.remove only removes the first one, which would
# leave stale duplicates later in sys.path and could shadow CPV modules if
# another importer prepends a different path later).
while _cpv_scripts_dir in sys.path:
    sys.path.remove(_cpv_scripts_dir)
sys.path.insert(0, _cpv_scripts_dir)

# 2. Write a temporary mypy config with safe remote-validation defaults.
_MYPY_REMOTE_CONFIG = """\
[mypy]
ignore_missing_imports = True
warn_return_any = False
warn_unused_configs = False
disable_error_code = no-any-return, import-untyped
"""

_tmpfile = tempfile.NamedTemporaryFile(mode="w", suffix=".ini", prefix="cpv_mypy_", delete=False)
_tmpfile.write(_MYPY_REMOTE_CONFIG)
_tmpfile.close()
# Use missing_ok=True: if the OS/tmp cleaner already removed the file (e.g.
# long-running session, sandbox cleanup), os.unlink would raise and Python's
# atexit machinery prints an ugly traceback to stderr on interpreter exit.
atexit.register(lambda: Path(_tmpfile.name).unlink(missing_ok=True))


# WHY (#319): SIGTERM ends the process without running atexit, so the mypy config above was
# left in the temp folder on every killed run. Unlink it from a SIGTERM handler, then re-raise
# SIGTERM with the default disposition so the exit status stays the same. Install it only when no
# handler exists yet: a handler set by the host is never replaced.
def _unlink_mypy_config_on_sigterm(signum: int, frame: object) -> None:
    # An unlink error (a read-only temp folder, say) must not swallow SIGTERM: the reset and the re-kill
    # below are always reached, so the process still ends by SIGTERM.
    try:
        Path(_tmpfile.name).unlink(missing_ok=True)
    except OSError:
        pass
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)


if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
    try:
        signal.signal(signal.SIGTERM, _unlink_mypy_config_on_sigterm)
    except ValueError:  # not the main thread: signal handlers cannot be installed here
        pass

os.environ["MYPY_CONFIG_FILE"] = _tmpfile.name

# 3. Strip MYPYPATH/PYTHONPATH — prevents stale module resolution
os.environ.pop("MYPYPATH", None)
os.environ.pop("PYTHONPATH", None)

# 4. Mark remote validation mode (scripts check this to skip --config-file)
os.environ["CPV_REMOTE_VALIDATION"] = "1"


# ── Script mapping ───────────────────────────────────────────────────────

# Short aliases → full script module names
_ALIASES: dict[str, str] = {
    # Short names (user-friendly)
    "plugin": "validate_plugin",
    "skill": "validate_skill_comprehensive",
    "hook": "validate_hook",
    "hooks": "validate_hook",
    "agent": "validate_agent",
    "agents": "validate_agent",
    "command": "validate_command",
    "security": "validate_security",
    # Single-agent security scan — the agent .md PLUS every REACHABLE skill in
    # its closure (SKILL.md + references/** + scripts/**). An agent's attack
    # surface is not its own file: a reachable skill's body enters its context
    # as instructions (spec `design/specs/agent-closure-and-variants.md` §4).
    "agent-security": "cpv_agent_security",
    "cpv_agent_security": "cpv_agent_security",
    # Compare an agent against its ALL-IN-ONE / ONE-FOR-ALL / PLUGIN-OMNI variants.
    # Tier 1 is a STATIC cost model (zero LLM calls); Tier 2 is opt-in and aggregates
    # REAL captured runs — it never simulates a number (spec §6).
    "agent-eval": "cpv_agent_eval",
    "cpv_agent_eval": "cpv_agent_eval",
    "cache": "validate_cache",
    "cache-audit": "validate_cache",
    "settings-marketplace": "validate_settings_marketplace",
    "settings": "validate_settings_marketplace",
    "telemetry": "validate_telemetry",
    "scoring": "validate_scoring",
    "marketplace": "validate_marketplace",
    "enterprise": "validate_enterprise",
    "mcp": "validate_mcp",
    "lsp": "validate_lsp",
    "docs": "validate_documentation",
    "documentation": "validate_documentation",
    "encoding": "validate_encoding",
    "rules": "validate_rules",
    "xref": "validate_xref",
    "doctor": "manage_doctor",
    "registry": "manage_registry",
    "github": "manage_github_validate",
    "standardize": "standardize_plugin",
    # Lint engine — wraps ruff / mypy / shellcheck, dispatched from menu-tree §3.1.5.6
    "lint": "cpv_lint_engine",
    "cpv_lint_engine": "cpv_lint_engine",
    # CI-parity preflight — runs the jscpd / actionlint / mypy / `uv sync --extra dev`
    # / static-CIP gates that `validate_plugin --strict` omits but the adopting
    # plugin's GitHub-CI ci.yml Lint job runs (the #137-143 parity gap, TRDD-8eee537a).
    "ci-preflight": "cpv_ci_preflight",
    "cpv_ci_preflight": "cpv_ci_preflight",
    # CPVPPC canon verifier (TRDD-DFRPRZYD P1) — in-process, NOT a subprocess:
    # verify.py is a cpvppc package module, not a scripts/-root script, so the
    # module-import path below cannot resolve it. Verdict exit codes pass
    # through verbatim (0/1/5/6): 5 UNKNOWN and 6 NOT-DECLARED are verdict
    # categories, NOT the 0-4 validator vocabulary, and remapping them would
    # turn "could not check" and "no canon declared" into validator severities.
    "cpvppc": "cpvppc_mode",
    # Linux fork-parity probe — re-runs a command with the multiprocessing
    # default forced to fork, so a macOS dev (default spawn) exercises the path
    # Linux CI takes. v3.23.0 shipped a fork deadlock no local gate could see.
    "fork-parity": "cpv_fork_parity",
    "cpv_fork_parity": "cpv_fork_parity",
    # Scope validators (validate a project's .claude/ config, separating
    # git-tracked "project" elements from non-git-tracked "local" elements)
    "local-scope": "validate_local_scope",
    "project-scope": "validate_project_scope",
    "cpv-validate-local-scope": "validate_local_scope",
    "cpv-validate-project-scope": "validate_project_scope",
    # Full script names (also accepted)
    "validate_plugin": "validate_plugin",
    "validate_skill": "validate_skill_comprehensive",
    "validate_skill_comprehensive": "validate_skill_comprehensive",
    "validate_hook": "validate_hook",
    "validate_hooks": "validate_hook",
    "validate_agent": "validate_agent",
    "validate_agents": "validate_agent",
    "validate_command": "validate_command",
    "validate_security": "validate_security",
    "validate_cache": "validate_cache",
    "validate_settings_marketplace": "validate_settings_marketplace",
    "validate_telemetry": "validate_telemetry",
    "validate_scoring": "validate_scoring",
    "validate_marketplace": "validate_marketplace",
    "validate_enterprise": "validate_enterprise",
    "validate_mcp": "validate_mcp",
    "validate_lsp": "validate_lsp",
    "validate_documentation": "validate_documentation",
    "validate_encoding": "validate_encoding",
    "validate_rules": "validate_rules",
    "validate_xref": "validate_xref",
    "validate_marketplace_pipeline": "validate_marketplace_pipeline",
    "manage_doctor": "manage_doctor",
    "manage_registry": "manage_registry",
    "manage_github_validate": "manage_github_validate",
    "standardize_plugin": "standardize_plugin",
    "standardize_marketplace": "standardize_marketplace",
    "bump_version": "bump_version",
    "validate_local_scope": "validate_local_scope",
    "validate_project_scope": "validate_project_scope",
}

# For --help display: short alias → description
_COMMANDS: dict[str, str] = {
    "plugin": "Full plugin validation (all 17 checks + linting)",
    "skill": "Skill validation (190+ rules)",
    "hook": "Hook configuration validation (27 events, 4 types)",
    "agent": "Agent definition validation",
    "command": "Command definition validation",
    "security": "Security vulnerability scan",
    "agent-security": "Security-scan ONE agent plus its reachable skill closure",
    "agent-eval": "Compare an agent against its ALL-IN-ONE / ONE-FOR-ALL / PLUGIN-OMNI variants",
    "cache": "Prompt-cache invalidation audit (CA-01..CA-07)",
    "settings-marketplace": "Validate marketplace JSON in settings.json",
    "telemetry": "OTEL telemetry supply-chain risk validation",
    "scoring": "Quality score calculation",
    "marketplace": "Marketplace manifest validation",
    "enterprise": "Enterprise compliance check",
    "mcp": "MCP server config validation",
    "lsp": "LSP server config validation",
    "docs": "Documentation completeness check",
    "encoding": "File encoding validation (UTF-8, BOM, line endings)",
    "rules": "Rules directory validation",
    "xref": "Cross-reference validation",
    "doctor": "Health-check installed plugins and settings",
    "ci-preflight": "Local CI-parity preflight (jscpd/actionlint/mypy/dev-extra + Mega-Linter probes + CIP-1..8)",
    "cpvppc": "CPVPPC publishing-canon verdict (COMPLIANT/NON-COMPLIANT/UNKNOWN/NOT-DECLARED; exit 0/1/5/6)",
    "fork-parity": "Linux fork-parity probe (re-run the suite with multiprocessing forced to fork, as Linux does)",
    "standardize": "Audit and fix plugin repo to match standards",
    "local-scope": "Local scope validation (non-git-tracked .claude/ elements)",
    "project-scope": "Project scope validation (git-tracked .claude/ elements)",
}


def main() -> int:
    # #256: never read or write bytecode in a process that runs the integrity check. A
    # __pycache__/*.pyc whose header matches the verified .py is loaded INSTEAD of it, so a
    # planted pyc runs unverified code while the integrity check passes (and a pyc for the
    # verifier itself makes the check pass for a tampered source). This block must stay inline
    # and run before the first CPV import: a shared helper would itself be loaded from a pyc.
    # Pointing the prefix at this file (an existing regular file, absolute so a changed working
    # directory cannot matter) makes every cache read fail with OSError, so every module is
    # compiled from source; no trusted cache directory is introduced. The environment copies
    # reach child interpreters (the validator this launcher dispatches to, spawn workers).
    # Not gated on __name__: under the wheel console script this runs as scripts.remote_validation.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.path.abspath(__file__)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PYTHONPYCACHEPREFIX"] = os.path.abspath(__file__)

    # Bound the run before anything else (#190). This is the process the
    # reporter found orphaned at ppid=1, 3h and 11h old — `cpv-remote-validate`
    # is the launcher, so the budget has to start here and not only in the
    # validator it dispatches to.
    from cpv_watchdog import arm as _arm_watchdog  # noqa: PLC0415
    from cpv_watchdog import (  # noqa: PLC0415
        register_cleanup_path as _register_cleanup_path,
    )

    # The watchdog abort ends the process with os._exit, which skips the atexit unlink of the mypy
    # config above (#319): hand it the path so it removes the file before it exits.
    _register_cleanup_path(_tmpfile.name)
    _arm_watchdog()

    # Build help text with command table
    commands_help = "\n".join(f"  {name:<16s} {desc}" for name, desc in _COMMANDS.items())

    parser = argparse.ArgumentParser(
        prog="cpv-remote-validate",
        description="CPV Remote Validation Launcher — validate Claude Code plugins with full environment isolation.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Available commands:\n{commands_help}\n\n"
        "Examples:\n"
        "  cpv-remote-validate plugin /path/to/plugin\n"
        "  cpv-remote-validate skill /path/to/skill --strict\n"
        "  cpv-remote-validate plugin /path/to/plugin -o report.md --verbose\n",
    )
    parser.add_argument(
        "script",
        help="Validation command (e.g., plugin, skill, hook, security)",
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Path to the plugin, skill, or file to validate",
    )
    parser.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        help="Save the validation report to FILE (passed as --report to the script; ignored by the cpvppc mode)",
    )

    # Parse only the known args — the rest are passed through to the script
    args, extra = parser.parse_known_args()

    script_name = args.script
    if script_name.endswith(".py"):
        script_name = script_name[:-3]

    if script_name not in _ALIASES:
        parser.error(f"Unknown command: '{script_name}'\nAvailable: {', '.join(sorted(_COMMANDS))}")

    module_name = _ALIASES[script_name]

    # cpvppc is a verdict mode, not a script dispatch: run the package module
    # in-process (its main() takes argv and returns the verdict exit code) and
    # let 0/1/5/6 through untouched. -o/--output is consumed by the launcher's
    # own parser but verify.py has no --report flag; extra argv is forwarded
    # to cpvppc_main verbatim, so the launcher does not honor it either.
    if script_name == "cpvppc":
        if not args.target:
            parser.error("cpvppc requires a target repo path")
        from cpvppc.verify import main as cpvppc_main  # noqa: PLC0415

        return cpvppc_main([args.target, *extra])

    # Build the argv for the target script
    script_argv = [os.path.join(_cpv_scripts_dir, module_name + ".py")]
    if args.target:
        script_argv.append(args.target)
    if args.output:
        script_argv.extend(["--report", args.output])
    script_argv.extend(extra)

    sys.argv = script_argv

    # Import and run
    import importlib

    try:
        module = importlib.import_module(module_name)
    except ImportError as e:
        # e.g. stale alias pointing at a renamed script. Give a readable
        # error instead of a raw traceback, which users otherwise blame on
        # their own environment.
        print(f"cpv-remote-validate: failed to import '{module_name}': {e}", file=sys.stderr)
        return 1

    main_fn = getattr(module, "main", None)
    if not callable(main_fn):
        print(
            f"cpv-remote-validate: target script '{module_name}.py' has no callable main()",
            file=sys.stderr,
        )
        return 1

    result = main_fn()
    # Scripts that fall off the end of main() return None; passing None to
    # sys.exit silently reports exit code 0 even on a missed-return bug.
    # Coerce None → 0 explicitly and non-int returns → 1 so the exit code
    # always matches the underlying intent.
    if result is None:
        return 0
    if isinstance(result, int):
        return result
    return 1


if __name__ == "__main__":
    sys.exit(main())
