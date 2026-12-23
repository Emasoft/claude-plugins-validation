#!/usr/bin/env python3
"""Generate a Claude Code marketplace hub repository scaffold.

Marketplaces are HUBS ONLY -- they contain plugin metadata and pointers to
external GitHub repos, never plugin code. Each plugin lives in its own repo.

Usage:
    uv run scripts/generate_marketplace_repo.py <target-dir> \\
      --name <marketplace-name> --owner-name <owner-display-name> \\
      --description <desc> --github-owner <github-username> \\
      [--add-plugin <owner/repo>]... \\
      [--dry-run]

Exit codes:
    0 - Success
    1 - Error (invalid args, target exists, etc.)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

from cpv_launch_hint import cpv_run_command
from generate_plugin_repo import CPV_SUMMARY_MARKER
from setup_marketplace_automation import get_template_dir

# Reserved marketplace names. Imported, never copied: this used to be a private
# 6-name list that had drifted from EVERY spec-reserved name (claude-code-plugins,
# claude-tag-plugins, npm, gh, …), so the scaffolder would create a marketplace
# the validator then rejects as CRITICAL. standardize_marketplace owns the union
# of the spec sets (validate_marketplace) and the scaffolding-advice names.
from standardize_marketplace import RESERVED_MARKETPLACE_NAMES as RESERVED_NAMES

# -- Constants ----------------------------------------------------------------

# ── RC-8: the "the validator ACTUALLY RAN" proof markers ─────────────────────
#
# The handler these markers serve replaces one that was MISLEADING and, worse,
# FAIL-OPEN — the same defect wave 1 fixed in generate_plugin_repo.py's ci.yml /
# release.yml, still live here for MARKETPLACE repos:
#
#   * It reported ANY non-zero exit as "CRITICAL/MAJOR/MINOR/NIT". A cold
#     `uvx --from git+…` build that dies on a transient GitHub git-fetch exits 1
#     — byte-identical to a CRITICAL verdict — so an infra flake was triaged as a
#     validation failure.
#   * It treated ANY exit `>= 5` as "advisory WARNING-level" and PASSED. But CPV's
#     exit codes stop at 4 (cpv_validation_common: OK 0 / CRITICAL 1 / MAJOR 2 /
#     MINOR 3 / NIT 4 — WARNING never gets an exit code of its own), so `>= 5` is
#     NEVER a verdict: `uvx: command not found` (127) or an OOM-killed run (137)
#     SILENTLY GREENED the gate. That is a fail-OPEN hole, not a cosmetic
#     mislabel — the marketplace CI would pass having validated nothing.
#
# Because uvx itself also exits 1/2, the exit code ALONE cannot separate a real
# verdict from a crash. Each handler therefore also requires the validator's own
# machine-readable output line as PROOF that it ran and produced a verdict.
#
# Each marker below is emitted UNCONDITIONALLY on the exact code path the
# workflow uses (no --json, no --report) — verified against the source, not
# assumed:
#   * `plugin`      → validate_plugin.py's `SUMMARY: CRITICAL=…` (print_report).
#   * `marketplace` → validate_marketplace.py's format_report() header, printed
#                     by the `else:` branch of main() when no --report is passed.
#   * pipeline      → validate_marketplace_pipeline.py's format_text_report()
#                     `SUMMARY: <n> CRITICAL, …` line, likewise unconditional.
# The plugin marker is IMPORTED (not re-typed) so the plugin-side and
# marketplace-side handlers can never drift apart.
CPV_PLUGIN_VERDICT_MARKER = CPV_SUMMARY_MARKER
CPV_MARKETPLACE_VERDICT_MARKER = "Marketplace Validation Report"
CPV_PIPELINE_VERDICT_MARKER = "SUMMARY: "

# The infra-failure message every handler prints. One constant so all three sites
# say the same thing — the whole point of RC-8 is that an operator can tell an
# infra crash from a findings verdict at a glance.
_CPV_INFRA_FAILURE_ECHO = (
    "CPV validator FAILED TO RUN (exit $EXITVAR) — infra/network/install failure, "
    "NOT a validation verdict. No findings were produced; do not read this as "
    "CRITICAL/MAJOR/MINOR/NIT. See the log above (a cold 'uvx --from git+...' build "
    "can fail on a transient GitHub git-fetch)."
)


def _cpv_verdict_shell(
    *,
    label: str,
    exit_var: str,
    report_path: str,
    marker: str,
    indent: str,
    pass_echo: str,
    findings_action: str,
    infra_action: str,
) -> str:
    """Emit the shell that CLASSIFIES a CPV validator's exit code (RC-8).

    Three outcomes, and only three:

    * exit 0                          → pass. The marker is deliberately NOT
      required here, so a clean run can never be false-blocked by a future change
      to the validator's output format.
    * exit 1-4 **and** the marker      → real findings → fail, labelled findings.
    * anything else                   → the validator FAILED TO RUN → fail,
      labelled infra/network.

    Fail-CLOSED by design: an infra failure is not "no findings", so it must never
    green the gate — but it is now reported as what it actually is.

    The caller MUST capture the exit code with ``${PIPESTATUS[0]}``, not
    ``$?``: the validator is piped through ``tee``, and GitHub's default
    ``run:`` shell is ``bash -e {0}`` WITHOUT ``-o pipefail``, so ``$?`` after
    the pipeline is ``tee``'s status — success for every failed validation.
    The expansions are quoted because shellcheck cannot infer numeric-ness
    through ``PIPESTATUS`` and would flag SC2086, which actionlint turns into
    red CI for every scaffolded marketplace.

    Args:
        label: human name of the gate, used in the echoed messages.
        exit_var: the shell variable holding the captured exit code (no ``$``).
        report_path: the file the validator's combined output was captured to.
        marker: the proof-of-verdict line to grep for.
        indent: the leading whitespace every emitted line carries (YAML block).
        pass_echo: what to echo on a clean run.
        findings_action: the shell statement to run on a real findings verdict
            (``exit $exit_code`` at top level; ``failed=$((failed + 1))`` in a loop).
        infra_action: ditto for the infra-failure branch.
    """
    v = f"${exit_var}"
    infra_echo = _CPV_INFRA_FAILURE_ECHO.replace("$EXITVAR", v)
    lines = [
        # No `cat` here: the caller pipes through `tee`, so the report has
        # ALREADY been streamed. It was a trailing `cat` before, which a job
        # killed at its timeout never reaches — the log then said nothing at
        # all about what was in flight (#180).
        f'if [ "{v}" -eq 0 ]; then',
        f'  echo "{pass_echo}"',
        f'elif [ "{v}" -ge 1 ] && [ "{v}" -le 4 ] \\',
        f'     && grep -q "{marker}" "{report_path}"; then',
        f'  echo "::error::{label} failed (exit {v}: CRITICAL/MAJOR/MINOR/NIT found)"',
        f"  {findings_action}",
        "else",
        f'  echo "::error::{label} — {infra_echo}"',
        f"  {infra_action}",
        "fi",
    ]
    return "\n".join(indent + ln for ln in lines)


# Kebab-case pattern: lowercase letters, digits, single hyphens; a digit may come
# first. Mirrors cpv_validation_common.NAME_PATTERN (TRDD-ZO54IL46).
KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# ANSI colors for terminal output
GREEN = "\033[0;32m"
YELLOW = "\033[1;33m"
RED = "\033[0;31m"
BOLD = "\033[1m"
NC = "\033[0m"


# -- The canonical README plugin-versions renderer ----------------------------
#
# templates/scripts/render_readme_table.py is the ONE renderer: this generator
# EMITS it verbatim and setup_marketplace_automation.py COPIES the same file, so a
# marketplace scaffolded either way runs identical code. It is READ here rather
# than embedded as a string constant — an embedded copy is a second source that
# drifts silently, and the drift stays invisible until a --check gate reddens in
# somebody else's CI.


def _renderer_path() -> Path:
    """Absolute path of the canonical README plugin-versions renderer template."""
    return get_template_dir() / "scripts" / "render_readme_table.py"


def _renderer_source() -> str:
    """The renderer's source, emitted byte-for-byte into the scaffold."""
    return _renderer_path().read_text(encoding="utf-8")


def _render_versions_block(plugins: list[dict]) -> str:
    """Render the PLUGIN-VERSIONS block exactly as the emitted renderer would.

    The scaffolded README has to pass its own ``--check`` gate on the very first
    run, so this calls the renderer's own ``render()`` instead of re-deriving the
    table here. A hand-written approximation that differs by one space red-lights
    every fresh marketplace's CI, and looks like a renderer bug rather than a
    scaffold bug.

    LOAD-BEARING: executing the module runs its body, and what keeps that to imports
    and constants is the template's own ``if __name__ == "__main__":`` guard. Removing
    that guard from the template would make every scaffold run the renderer's
    ``main()`` mid-generation, against whatever directory it resolved.
    """
    path = _renderer_path()
    spec = importlib.util.spec_from_file_location("_cpv_render_readme_table", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the README plugin-versions renderer from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.render(plugins))


# -- Template Generators ------------------------------------------------------


def _marketplace_json(
    name: str,
    owner_name: str,
    description: str,
    plugins: list[dict],
) -> dict:
    """Build the marketplace.json data structure.

    Each plugin entry uses the hub-and-spoke source format:
    {"source": "github", "repo": "owner/repo"} -- never local paths.
    """
    return {
        "name": name,
        "version": "1.0.0",
        "owner": {"name": owner_name},
        "metadata": {"description": description},
        "plugins": plugins,
    }


def _plugin_entry(owner_repo: str) -> dict:
    """Build a single plugin entry from an owner/repo string.

    The description is a placeholder since we cannot fetch it without network
    access. Users should update it after generation.
    """
    # Extract the repo name as the plugin name (last segment of owner/repo)
    repo_name = owner_repo.split("/")[-1]
    return {
        "name": repo_name,
        "description": f"(update description for {repo_name})",
        "source": {"source": "github", "repo": owner_repo},
        "repository": f"https://github.com/{owner_repo}",
    }


def _readme(
    name: str,
    description: str,
    github_owner: str,
    plugins: list[dict],
) -> str:
    """Generate the README.md with a plugin catalog table."""
    # Build the plugin table rows
    rows = []
    for p in plugins:
        pname = p["name"]
        source = p.get("source", {})
        repo = source.get("repo", "") if isinstance(source, dict) else ""
        desc = p.get("description", "")
        repo_url = f"https://github.com/{repo}" if repo else ""
        install_cmd = f"`claude plugin install {pname}@{name}`"
        rows.append(f"| [{pname}]({repo_url}) | {desc} | {install_cmd} |")

    plugin_table = "\n".join(rows) if rows else "| (no plugins yet) | | |"

    # The install table comes FIRST — it is the marketplace README's primary job.
    # The generated versions block sits after it, and survives update_catalog.py's
    # region scan because that scan now stops at the START marker (see
    # _update_catalog_script).
    versions_block = _render_versions_block(plugins)

    return f"""# {name}

<!--BADGES-START-->
<!--BADGES-END-->

{description}

## Plugins

| Plugin | Description | Install |
|--------|-------------|---------|
{plugin_table}

{versions_block}

## Adding Your Plugin

To list your plugin in this marketplace:
1. Create your plugin in its own GitHub repo
2. Open a PR adding your plugin to the `plugins` array in `.claude-plugin/marketplace.json`

## Installation

```bash
claude plugin marketplace add {github_owner}/{name}
```

Restart Claude Code after adding the marketplace for it to take effect.

## Installing Plugins

```bash
# List available plugins
claude plugin search @{name}

# Install a specific plugin
claude plugin install <plugin-name>@{name}
```

## Updating Plugins

```bash
claude plugin update <plugin-name>@{name}
```

## Uninstall

```bash
# Remove a single plugin
claude plugin uninstall <plugin-name>@{name}

# Remove the marketplace
claude plugin marketplace remove {github_owner}/{name}
```

After uninstalling, restart Claude Code for changes to take effect.

## Troubleshooting

| Issue | Resolution |
|-------|------------|
| Plugin not found | Run `claude plugin search @{name}` to list available plugins |
| Install fails | Ensure `gh` CLI is authenticated: `gh auth status` |
| Plugin not loading | Restart Claude Code after install: exit and reopen |
| Marketplace not listed | Re-add: `claude plugin marketplace add {github_owner}/{name}` |
| Hook path not found after update | Run `git config core.hooksPath git-hooks` in the plugin directory |
| Old version after update | Run `claude plugin update <plugin-name>@{name}` and restart Claude Code |
"""


def _readme_local(
    name: str,
    description: str,
    plugins: list[dict],
) -> str:
    """Generate a LOCAL-only README without badges or GitHub install hints.

    Local marketplaces are never pushed to GitHub, so every command is wired
    to an absolute filesystem path. The reader should be able to copy-paste
    the `claude plugin marketplace add` line directly.
    """
    # Build the plugin table rows. Plugin entries in local marketplaces use
    # relative-path `source` strings (e.g. "./plugins/foo"), so there is no
    # repo URL to link to — show the plain name instead.
    rows = []
    for p in plugins:
        pname = p["name"]
        source = p.get("source", "")
        if isinstance(source, dict):
            src_display = source.get("repo") or source.get("path") or "(unknown)"
        else:
            src_display = str(source)
        desc = p.get("description", "")
        install_cmd = f"`claude plugin install {pname}@{name}`"
        rows.append(f"| {pname} | {desc} | `{src_display}` | {install_cmd} |")

    plugin_table = "\n".join(rows) if rows else "| (no plugins yet) | | | |"

    # Same ordering as the GitHub README: install table first, generated versions
    # block after it. A local marketplace has no CI, but it still ships
    # scripts/render_readme_table.py, so the block must be there to write into.
    versions_block = _render_versions_block(plugins)

    return f"""# {name} (local marketplace)

{description}

> This is a **local-only** Claude Code marketplace. It lives entirely on
> your filesystem — no GitHub repo, no CI, no workflows.

## Plugins

| Plugin | Description | Source | Install |
|--------|-------------|--------|---------|
{plugin_table}

{versions_block}

## Adding this marketplace to Claude Code

```bash
claude plugin marketplace add /absolute/path/to/this/directory
```

Replace `/absolute/path/to/this/directory` with the real absolute path to
this marketplace folder (the directory that contains `.claude-plugin/`).

Restart Claude Code after adding the marketplace for it to take effect.

## Adding plugins

Local marketplaces support two plugin source formats:

1. **Relative filesystem path** (recommended for local dev):
   ```json
   {{ "source": "./plugins/my-plugin" }}
   ```
   The path is resolved relative to the marketplace root.

2. **GitHub source** (mixed local+github marketplaces):
   ```json
   {{ "source": {{ "source": "github", "repo": "owner/repo" }} }}
   ```

You can also use the dev-link mode to symlink a plugin source directory
into `~/.claude/plugins/marketplaces/{name}/plugins/<plugin>/` so edits in
the source tree take effect without reinstalling. The script is part of the
CPV plugin: replace `/path/to/cpv` with the folder CPV is installed in.

```bash
uvx --python '>=3.12' --with pyyaml --with pathspec python /path/to/cpv/scripts/manage_plugin.py --dev-link /path/to/plugin-source {name}
```

## Installing Plugins

```bash
# List available plugins
claude plugin search @{name}

# Install a specific plugin
claude plugin install <plugin-name>@{name}
```

## Uninstall

```bash
# Remove a single plugin
claude plugin uninstall <plugin-name>@{name}

# Remove the marketplace itself
claude plugin marketplace remove /absolute/path/to/this/directory
```

After uninstalling, restart Claude Code for changes to take effect.

## Notes

- No `.github/workflows/` — this marketplace has no CI.
- No badges — nothing to badge when there is no remote.
- The `.githooks/pre-push` validator still runs if you decide to `git init`
  this folder; it accepts both GitHub-style and local-path plugin sources.
"""


def _gitignore() -> str:
    """Generate the .gitignore file."""
    return """# OS
.DS_Store
Thumbs.db

# Python
__pycache__/
*.py[cod]
*$py.class
*.so
.Python
*.egg-info/
.eggs/
dist/
build/
.venv/
venv/

# Type checking / linting
.mypy_cache/
.ruff_cache/

# IDE
.idea/
.vscode/
*.swp
*.swo
*~

# Node.js
node_modules/

# Logs
*.log
logs/

# Temp
tmp/
temp/
*.tmp

# Dev folders (never published)
*_dev/

# Environment
.env

# Claude Code local settings
.claude/

# TLDR cache
.tldr/

# LLM Externalizer output
llm_externalizer_output/
"""


def _validate_workflow() -> str:
    """Generate .github/workflows/validate.yml for marketplace CI.

    Runs the official CPV marketplace validator via `uvx cpv-remote-validate
    marketplace . --strict`, fetched live from GitHub. Supports BOTH layouts:

    - Layout A (hub-and-spoke): `cpv-remote-validate marketplace . --strict`
      is sufficient — it validates marketplace.json plus the pipeline wiring.
    - Layout B (nested plugins under `plugins/<name>/`): after the marketplace
      pass, iterates over every subdirectory of `plugins/` and runs
      `cpv-remote-validate plugin <subdir> --strict` against each one, so a
      broken nested plugin blocks the marketplace CI the same way it blocks
      the per-plugin CI.

    Both invocations use the same github+uvx pattern used by every other
    CPV template (see scripts/generate_plugin_repo.py ci.yml / release.yml /
    validate.yml), so the rules and the CPV version stay in sync.

    RC-8: all THREE validator steps classify the exit code through
    :func:`_cpv_verdict_shell`, so an infra/network crash (a cold `uvx --from
    git+…` build that dies on a transient GitHub git-fetch, `uvx: command not
    found`, an OOM kill) is reported AS an infra failure and FAILS the job. The
    handler it replaces silently PASSED on any exit >= 5 — a fail-open hole that
    greened the marketplace CI while validating nothing.

    The workflow body is a plain (non-f) string because it contains GitHub's
    `${{ … }}` expressions, which an f-string would require escaping. The three
    run-blocks are therefore spliced in via placeholder substitution rather than
    interpolation.
    """
    return (
        """name: Marketplace Validation

on:
  push:
    branches: [main, master]
  pull_request:
    branches: [main, master]

# Least-privilege token + cancel-in-progress, matching generate_plugin_repo.py.
permissions:
  contents: read

concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

jobs:
  validate:
    name: Validate
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4

      - name: Install uv
        # SHA-pinned (matches generate_plugin_repo.py) per CPV's gh-actions rule.
        uses: astral-sh/setup-uv@e4db8464a088ece1b920f60402e813ea4de65b8f # v4

      - name: Set up Python
        run: uv python install 3.12

      - name: Validate marketplace (remote CPV, --strict)
        # Fetches the current CPV marketplace validator from GitHub. Blocks on
        # CRITICAL(1)/MAJOR(2)/MINOR(3)/NIT(4). RC-8: an exit code outside 1-4,
        # or a 1-4 with no verdict line, means the validator never RAN (a failed
        # uvx/git fetch exits 1 or 2 exactly like a findings verdict) — that is
        # an infra failure and it FAILS the job, it does not silently pass.
        # Works for BOTH Layout A and Layout B marketplaces.
        # The report is captured OUTSIDE the checkout ($RUNNER_TEMP) so the
        # validator can never scan its own half-written output.
        env:
          PYTHONUNBUFFERED: "1"
        run: |
          set +e
          uvx --from git+https://github.com/Emasoft/claude-plugins-validation \\
              --with pyyaml \\
              cpv-remote-validate marketplace . --strict \\
              2>&1 | tee "$RUNNER_TEMP/cpv-marketplace-report.txt"
          exit_code=${PIPESTATUS[0]}
          set -e
__CPV_MARKETPLACE_BLOCK__

      - name: Detect Layout B (nested plugins)
        id: layout
        # `"$GITHUB_OUTPUT"` is QUOTED: shellcheck SC2086 flags the bare form, so
        # an unquoted redirect made the emitted workflow fail `actionlint` —
        # exactly the "the scaffold cannot pass its own canonical lint" class this
        # wave exists to kill. (Pre-existing; found while fixing RC-8 here.)
        run: |
          if [ -d "plugins" ] && find plugins -mindepth 2 -maxdepth 2 -name plugin.json -path '*/.claude-plugin/plugin.json' -print -quit | grep -q .; then
            echo "is_layout_b=true" >> "$GITHUB_OUTPUT"
            echo "Layout B detected — plugins nested under plugins/"
          else
            echo "is_layout_b=false" >> "$GITHUB_OUTPUT"
            echo "Layout A (or no nested plugins) — skipping per-plugin validation"
          fi

      - name: Validate each nested plugin (Layout B, remote CPV, --strict)
        # For Layout B marketplaces every subdirectory under plugins/ must
        # pass the full plugin validator — broken nested plugins block the
        # marketplace CI the same way they block a per-plugin CI.
        if: steps.layout.outputs.is_layout_b == 'true'
        env:
          PYTHONUNBUFFERED: "1"
        run: |
          set -e
          failed=0
          for plugin_dir in plugins/*/; do
            plugin_dir=${plugin_dir%/}
            [ -d "$plugin_dir" ] || continue
            [ -f "$plugin_dir/.claude-plugin/plugin.json" ] || continue
            echo ""
            echo "=== Validating $plugin_dir ==="
            set +e
            uvx --from git+https://github.com/Emasoft/claude-plugins-validation \\
                --with pyyaml \\
                cpv-remote-validate plugin "$plugin_dir" --strict \\
                2>&1 | tee "$RUNNER_TEMP/cpv-plugin-report.txt"
            rc=${PIPESTATUS[0]}
            set -e
__CPV_PLUGIN_BLOCK__
          done
          if [ $failed -gt 0 ]; then
            echo "::error::$failed nested plugin(s) failed validation"
            exit 1
          fi

      - name: Validate marketplace pipeline wiring (remote CPV)
        # Also run the marketplace_pipeline validator to check publish.py,
        # cliff.toml, CI workflows, tag discipline, and secrets. Its exit codes
        # are the same 0-4 verdict scale (see its report.exit_code(): A→0, B/C→3,
        # D→2, F→1), so the same RC-8 classification applies: a code outside 1-4,
        # or a 1-4 with no verdict line, is an infra failure — fail, don't pass.
        env:
          PYTHONUNBUFFERED: "1"
        run: |
          set +e
          uvx --from git+https://github.com/Emasoft/claude-plugins-validation \\
              --with pyyaml \\
              cpv-remote-validate validate_marketplace_pipeline . --strict \\
              2>&1 | tee "$RUNNER_TEMP/cpv-pipeline-report.txt"
          exit_code=${PIPESTATUS[0]}
          set -e
__CPV_PIPELINE_BLOCK__
""".replace(
            "__CPV_MARKETPLACE_BLOCK__",
            _cpv_verdict_shell(
                label="Marketplace validation",
                exit_var="exit_code",
                report_path="$RUNNER_TEMP/cpv-marketplace-report.txt",
                marker=CPV_MARKETPLACE_VERDICT_MARKER,
                indent=" " * 10,
                pass_echo="Marketplace validation passed",
                findings_action='exit "$exit_code"',
                infra_action="exit 1",
            ),
        )
        .replace(
            "__CPV_PLUGIN_BLOCK__",
            _cpv_verdict_shell(
                label="$plugin_dir",
                exit_var="rc",
                report_path="$RUNNER_TEMP/cpv-plugin-report.txt",
                marker=CPV_PLUGIN_VERDICT_MARKER,
                indent=" " * 12,
                pass_echo="$plugin_dir: passed",
                # Inside the per-plugin loop: COUNT the failure and keep going, so
                # one broken nested plugin does not hide the others. The loop's
                # trailing `if [ $failed -gt 0 ]` still fails the job. An infra
                # crash counts too — it is NOT a pass.
                findings_action="failed=$((failed + 1))",
                infra_action="failed=$((failed + 1))",
            ),
        )
        .replace(
            "__CPV_PIPELINE_BLOCK__",
            _cpv_verdict_shell(
                label="Marketplace pipeline validation",
                exit_var="exit_code",
                report_path="$RUNNER_TEMP/cpv-pipeline-report.txt",
                marker=CPV_PIPELINE_VERDICT_MARKER,
                indent=" " * 10,
                pass_echo="Marketplace pipeline validation passed",
                findings_action='exit "$exit_code"',
                infra_action="exit 1",
            ),
        )
    )


def _update_catalog_workflow(name: str) -> str:
    """Generate .github/workflows/update-catalog.yml to regenerate README."""
    _ = name  # unused but kept for consistent signature
    return """name: Update Catalog

on:
  push:
    branches: [main, master]
    paths:
      - '.claude-plugin/marketplace.json'

permissions:
  contents: write

# Serialize to prevent race conditions on git push
concurrency:
  group: update-catalog
  cancel-in-progress: false

jobs:
  update-readme:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
        with:
          token: ${{ secrets.GITHUB_TOKEN }}

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'

      - name: Configure git
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "github-actions[bot]@users.noreply.github.com"

      - name: Regenerate README catalog
        run: python scripts/update_catalog.py

      - name: Regenerate README plugin-versions table
        id: versions
        # BEFORE the change-check, so a README-only diff is still committed. The two
        # renderers own DISJOINT regions: update_catalog.py owns the `## Plugins`
        # install table, this owns the block between the PLUGIN-VERSIONS markers.
        #
        # SKIPPED on ONE case only: `plugins` is present, IS a list, and is EMPTY.
        # This step runs UNATTENDED on every marketplace.json push, so an accidentally
        # emptied manifest would otherwise have its table blanked AND COMMITTED here —
        # and the --check gate would then PASS, because README and manifest now agree.
        # The gate would arrive after the damage it exists to catch. Leaving the rows
        # in place makes --check go RED instead, so a human investigates.
        #
        # The discrimination has to be exactly the renderer's own: a MISSING `plugins`
        # key and a NON-LIST `plugins` both "count zero" under any naive count, so a
        # count-based skip would silently swallow the two structural failures the
        # renderer refuses loudly — the same inversion, one layer up. Those fall
        # through to the renderer, which exits 1 and reddens the job.
        #
        # The guard lives here, not in render_readme_table.py: that script is
        # byte-pinned across three copies and stays flag-free, and a HUMAN running it
        # by hand must still be able to blank the table deliberately. Unattended-bot
        # versus human is the whole distinction.
        run: |
          if python -c 'import json, sys; d = json.load(open(".claude-plugin/marketplace.json", encoding="utf-8")); p = d.get("plugins") if isinstance(d, dict) else None; sys.exit(0 if isinstance(p, list) and not p else 1)' 2>/dev/null; then
            echo "manifest_empty=true" >> "$GITHUB_OUTPUT"
            echo "::warning::.claude-plugin/marketplace.json declares an EMPTY plugin list - SKIPPING the README plugin-versions rewrite, and skipping the commit, so an accidental emptying cannot blank and commit the table. If this is intentional, run 'python scripts/render_readme_table.py' by hand and commit the result."
          else
            echo "manifest_empty=false" >> "$GITHUB_OUTPUT"
            python scripts/render_readme_table.py
          fi

      - name: Check for changes
        id: changes
        # `"$GITHUB_OUTPUT"` is QUOTED — the bare form trips shellcheck SC2086, so
        # the emitted workflow failed `actionlint`. A scaffold that cannot pass its
        # own canonical lint is exactly the defect this wave exists to kill.
        run: |
          if git diff --quiet README.md; then
            echo "has_changes=false" >> "$GITHUB_OUTPUT"
          else
            echo "has_changes=true" >> "$GITHUB_OUTPUT"
          fi

      - name: Commit and push
        # The second clause is R5's other half: on the empty-manifest path the
        # renderer was skipped, and the commit is skipped with it. Otherwise
        # update_catalog.py's own blanked install table would still be committed,
        # which is the same unattended damage by a different route.
        if: steps.changes.outputs.has_changes == 'true' && steps.versions.outputs.manifest_empty != 'true'
        run: |
          git add README.md
          git commit -m "docs: regenerate plugin catalog from marketplace.json"
          pushed=0
          for attempt in 1 2 3; do
            if git push; then
              echo "Push succeeded on attempt $attempt"
              pushed=1
              break
            fi
            echo "Push failed (attempt $attempt), pulling and retrying..."
            git pull --rebase origin ${{ github.event.repository.default_branch }}
          done
          if [ "$pushed" -ne 1 ]; then
            echo "::error::All 3 push attempts failed; catalog update was not pushed."
            exit 1
          fi

      - name: Summary
        # ONE block redirect, and the target QUOTED. The bare `$GITHUB_STEP_SUMMARY`
        # tripped shellcheck SC2086, and three consecutive `>>` to the same file trip
        # SC2129 — both fail `actionlint`, so the emitted workflow could not pass the
        # canonical lint it ships with.
        run: |
          {
            echo "## Catalog Update Summary"
            echo ""
            echo "README.md regenerated from marketplace.json"
          } >> "$GITHUB_STEP_SUMMARY"
"""


def _validate_readme_table_workflow() -> str:
    """Generate .github/workflows/validate-readme-table.yml — the --check drift gate.

    The README plugin-versions table is DERIVED from marketplace.json. Without a
    gate, a hand-edit or a skipped Update-Catalog run leaves it stale and nothing
    says so. `--check` never writes; it exits 1 when a re-render would differ.

    Deliberately its own workflow rather than a step inside validate.yml: this
    needs no CPV install and no network, so it stays green (and fast) even when a
    cold `uvx --from git+...` build is failing, which is exactly when a drift
    report is easiest to misread as an infra flake.
    """
    return """name: Validate README Table

on:
  push:
    branches: [main, master]
  pull_request:
    branches: [main, master]

permissions:
  contents: read

concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

jobs:
  readme-table:
    name: README table
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'

      - name: Check the README plugin-versions table is current
        # Exits 1 when re-rendering marketplace.json would change README.md.
        # Fix locally with: python scripts/render_readme_table.py
        run: python scripts/render_readme_table.py --check
"""


def _update_catalog_script(name: str) -> str:
    """Generate scripts/update_catalog.py that reads marketplace.json and updates README."""
    return f'''#!/usr/bin/env python3
"""update_catalog.py - Regenerate the plugin catalog table in README.md.

Reads .claude-plugin/marketplace.json and writes the plugin table into
README.md between the Plugins heading and the next heading.

Usage:
    python scripts/update_catalog.py [MARKETPLACE_DIR]

MARKETPLACE_DIR is an optional positional path to the marketplace repo
root (the directory containing .claude-plugin/). Defaults to the current
working directory when omitted.

Exit codes:
    0 - Success
    1 - Error
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Opening line of the generated plugin-versions block, which
# scripts/render_readme_table.py owns. This script must never consume it.
PLUGIN_VERSIONS_START = "<!-- PLUGIN-VERSIONS-START -->"


def main() -> int:
    """Regenerate plugin catalog table in README.md from marketplace.json."""
    # Determine marketplace directory (repo root)
    if len(sys.argv) > 1 and sys.argv[1] != "--help":
        marketplace_dir = Path(sys.argv[1])
    else:
        marketplace_dir = Path.cwd()

    marketplace_json = marketplace_dir / ".claude-plugin" / "marketplace.json"
    readme_path = marketplace_dir / "README.md"

    if not marketplace_json.exists():
        print(f"Error: {{marketplace_json}} not found", file=sys.stderr)
        return 1

    # Load marketplace data
    with open(marketplace_json, "r", encoding="utf-8") as f:
        data = json.load(f)

    mkt_name = data.get("name", "{name}")
    plugins = data.get("plugins", [])

    # Build plugin table rows
    rows = []
    for p in plugins:
        pname = p.get("name", "unknown")
        source = p.get("source", {{}})
        repo = source.get("repo", "") if isinstance(source, dict) else ""
        desc = p.get("description", "")
        repo_url = f"https://github.com/{{repo}}" if repo else ""
        install_cmd = f"`claude plugin install {{pname}}@{{mkt_name}}`"
        rows.append(f"| [{{pname}}]({{repo_url}}) | {{desc}} | {{install_cmd}} |")

    table_header = """| Plugin | Description | Install |
|--------|-------------|---------|"""
    table = table_header + "\\n" + "\\n".join(rows) if rows else table_header + "\\n| (no plugins yet) | | |"

    # Read existing README
    if not readme_path.exists():
        print(f"Error: {{readme_path}} not found", file=sys.stderr)
        return 1

    content = readme_path.read_text(encoding="utf-8")

    # Replace the Plugins section table (between "## Plugins" and the next "##")
    lines = content.split("\\n")
    new_lines: list[str] = []
    in_plugins_section = False
    table_replaced = False

    for line in lines:
        if line.strip() == "## Plugins":
            in_plugins_section = True
            new_lines.append(line)
            new_lines.append("")
            # Insert the new table
            new_lines.append(table)
            new_lines.append("")
            table_replaced = True
            continue

        if in_plugins_section:
            # Stop at the next heading OR at the plugin-versions block. That block
            # opens with an HTML COMMENT, not a "## " heading, so a heading-only stop
            # DELETED its START marker: every non-heading line inside the section is
            # dropped, and render_readme_table.py's --check gate then stays red with
            # no way to fix it from the manifest.
            if line.strip() == PLUGIN_VERSIONS_START or (
                line.startswith("## ") and line.strip() != "## Plugins"
            ):
                in_plugins_section = False
                new_lines.append(line)
            # Skip everything else in the plugins section (old table lines)
            continue

        new_lines.append(line)

    if not table_replaced:
        print("Warning: ## Plugins section not found in README.md", file=sys.stderr)
        return 0

    readme_path.write_text("\\n".join(new_lines), encoding="utf-8")
    print(f"Updated README.md with {{len(plugins)}} plugin(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _cliff_toml(name: str, github_owner: str) -> str:
    """Generate cliff.toml for git-cliff changelog generation."""
    return f"""# git-cliff configuration for {name} marketplace
# https://git-cliff.org/docs/configuration

[changelog]
# changelog header
header = \"\"\"
# Changelog

All notable changes to this project will be documented in this file.

\"\"\"
# template for the changelog body
body = \"\"\"
{{% if version %}}\\
    ## [{{{{ version | trim_start_matches(pat="v") }}}}] - {{{{ timestamp | date(format="%Y-%m-%d") }}}}
{{% else %}}\\
    ## [Unreleased]
{{% endif %}}\\
{{% for group, commits in commits | group_by(attribute="group") %}}
    ### {{{{ group | striptags | trim | upper_first }}}}
    {{% for commit in commits %}}
        - {{% if commit.scope %}}**{{{{ commit.scope }}}}:** {{% endif %}}\\
            {{{{ commit.message | upper_first }}}}\\
            {{% if commit.breaking %}} [**BREAKING**]{{% endif %}}\\
    {{% endfor %}}
{{% endfor %}}\\n
\"\"\"
# template for the changelog footer
footer = \"\"\"
---
*Generated by [git-cliff](https://git-cliff.org)*
\"\"\"
# remove the leading and trailing whitespace from the templates
trim = true
# postprocessors
postprocessors = []

[git]
# parse the commits based on https://www.conventionalcommits.org
conventional_commits = true
# filter out the commits that are not conventional
filter_unconventional = true
# process each line of a commit as an individual commit
split_commits = false
# regex for preprocessing the commit messages
commit_preprocessors = [
  # Replace issue numbers
  {{ pattern = '\\((\\w+\\s)?#([0-9]+)\\)', replace = "([#${{2}}](https://github.com/{github_owner}/{name}/issues/${{2}}))" }},
  # Remove trailing whitespace
  {{ pattern = '\\s+$', replace = "" }},
]
# regex for parsing and grouping commits
commit_parsers = [
  {{ message = "^feat", group = "Features" }},
  {{ message = "^fix", group = "Bug Fixes" }},
  {{ message = "^doc", group = "Documentation" }},
  {{ message = "^perf", group = "Performance" }},
  {{ message = "^refactor", group = "Refactor" }},
  {{ message = "^style", group = "Styling" }},
  {{ message = "^test", group = "Testing" }},
  {{ message = "^chore\\\\(release\\\\)", skip = true }},
  {{ message = "^chore\\\\(deps\\\\)", skip = true }},
  {{ message = "^chore\\\\(pr\\\\)", skip = true }},
  {{ message = "^chore\\\\(pull\\\\)", skip = true }},
  {{ message = "^chore|^ci", group = "Miscellaneous Tasks" }},
  {{ body = ".*security", group = "Security" }},
  {{ message = "^revert", group = "Revert" }},
]
# protect breaking changes from being skipped due to matching a skipping commit_parser
protect_breaking_commits = false
# filter out the commits that are not matched by commit parsers
filter_commits = false
# regex for matching git tags
tag_pattern = "v[0-9].*"
# regex for skipping tags
skip_tags = ""
# regex for ignoring tags
ignore_tags = ""
# sort the tags topologically
topo_order = false
# sort the commits inside sections by oldest/newest order
sort_commits = "oldest"
"""


def _pre_push_hook(local: bool = False) -> str:
    """Generate .githooks/pre-push that validates marketplace.json.

    When ``local=True`` the emitted hook accepts both GitHub-style sources
    ({"source": "github", "repo": "..."}) AND local-path sources (relative
    path strings like "./plugins/foo"). Local marketplaces would otherwise
    fail the hub-and-spoke check at line 647-648 of the strict version.
    """
    if local:
        # Local marketplaces allow both dict-form GitHub sources and relative
        # path-string sources. A relative path means the plugin ships inside
        # the marketplace tree (or dev-linked via manage_plugin --dev-link).
        source_check_body = """        source = p.get("source")
        if not source:
            errors.append(f"Plugin '{pname}': missing source")
        elif isinstance(source, dict):
            src_type = source.get("source")
            if src_type not in ("github", "git-subdir", "url", "npm"):
                errors.append(
                    f"Plugin '{pname}': source.source must be "
                    f"'github'|'git-subdir'|'url'|'npm' (got {src_type!r})"
                )
            if src_type == "github":
                repo = source.get("repo", "")
                if not repo or "/" not in repo:
                    errors.append(f"Plugin '{pname}': github source needs repo owner/repo")
        elif isinstance(source, str):
            # Relative path source — marketplace must ship the plugin dir.
            if source.startswith("/") or ".." in source.split("/"):
                errors.append(
                    f"Plugin '{pname}': local path source must be relative and stay "
                    f"inside the marketplace tree (no leading '/' or '..')"
                )
        else:
            errors.append(
                f"Plugin '{pname}': source must be an object or a relative path string"
            )"""
    else:
        source_check_body = """        source = p.get("source")
        if not source:
            errors.append(f"Plugin '{pname}': missing source")
        elif isinstance(source, dict):
            if source.get("source") != "github":
                errors.append(f"Plugin '{pname}': source.source must be 'github'")
            if not source.get("repo"):
                errors.append(f"Plugin '{pname}': source.repo is required")
            elif "/" not in source.get("repo", ""):
                errors.append(f"Plugin '{pname}': source.repo must be owner/repo format")
        else:
            errors.append(f"Plugin '{pname}': source must be an object (hub-and-spoke)")"""

    mode_label = "local" if local else "hub-and-spoke"

    return f"""#!/usr/bin/env python3
\"\"\"pre-push hook - Validates marketplace.json before push ({mode_label} mode).

Ensures marketplace.json is valid JSON with required fields and all plugin
entries have proper source values. In local mode, relative path strings
and GitHub-style dict sources are both accepted. In hub-and-spoke mode,
only GitHub-style dict sources are accepted.

Install:
    git config core.hooksPath .githooks
\"\"\"

from __future__ import annotations

import json
import sys
from pathlib import Path

RED = "\\033[0;31m"
GREEN = "\\033[0;32m"
NC = "\\033[0m"


def validate_marketplace_json(repo_root: Path) -> tuple[bool, list[str]]:
    \"\"\"Validate marketplace.json structure and plugin entries.\"\"\"
    errors: list[str] = []
    mj_path = repo_root / ".claude-plugin" / "marketplace.json"

    if not mj_path.exists():
        errors.append("marketplace.json not found at .claude-plugin/marketplace.json")
        return False, errors

    try:
        with open(mj_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        errors.append(f"marketplace.json is not valid JSON: {{e}}")
        return False, errors

    # Required top-level fields
    if not data.get("name"):
        errors.append("Missing required field: name")
    if not data.get("owner"):
        errors.append("Missing required field: owner")
    elif not data.get("owner", {{}}).get("name"):
        errors.append("Missing required field: owner.name")
    if "plugins" not in data:
        errors.append("Missing required field: plugins")

    # Validate each plugin entry
    seen_names: set[str] = set()
    for i, p in enumerate(data.get("plugins", [])):
        pname = p.get("name", f"(entry {{i}})")

        if not p.get("name"):
            errors.append(f"Plugin entry {{i}}: missing name")
            continue

        if pname in seen_names:
            errors.append(f"Plugin '{{pname}}': duplicate name")
        seen_names.add(pname)

{source_check_body}

    return len(errors) == 0, errors


def main() -> int:
    \"\"\"Run pre-push validation.\"\"\"
    repo_root = Path(__file__).resolve().parent.parent
    print("Running pre-push marketplace validation ({mode_label} mode)...")

    passed, errors = validate_marketplace_json(repo_root)

    if passed:
        print(f"{{GREEN}}Marketplace validation passed{{NC}}")
        return 0

    print(f"{{RED}}Marketplace validation FAILED:{{NC}}")
    for err in errors:
        print(f"  - {{err}}")
    print(f"\\n{{RED}}Push blocked. Fix the issues above.{{NC}}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
"""


# -- Validation ---------------------------------------------------------------


def validate_name(name: str) -> str | None:
    """Validate marketplace name. Returns error message or None if valid."""
    if not name:
        return "Marketplace name cannot be empty"
    if name.lower() in RESERVED_NAMES:  # CC refuses these in any casing
        return f"'{name}' is a reserved marketplace name"
    if not KEBAB_RE.match(name):
        return f"'{name}' is not valid kebab-case (lowercase letters, digits, hyphens)"
    return None


def validate_plugin_repo(repo: str) -> str | None:
    """Validate an owner/repo string. Returns error message or None if valid."""
    if "/" not in repo:
        return f"'{repo}' must be in owner/repo format"
    parts = repo.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return f"'{repo}' must be in owner/repo format (exactly two parts)"
    return None


# -- File Writing -------------------------------------------------------------


def write_file(path: Path, content: str, dry_run: bool) -> None:
    """Write content to a file, creating parent directories as needed."""
    if dry_run:
        print(f"  {YELLOW}[DRY-RUN]{NC} Would create {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    print(f"  {GREEN}Created{NC} {path}")


def write_json(path: Path, data: dict, dry_run: bool) -> None:
    """Write a JSON file with pretty formatting."""
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    write_file(path, content, dry_run)


def make_executable(path: Path, dry_run: bool) -> None:
    """Make a file executable (chmod +x)."""
    if dry_run:
        return
    path.chmod(path.stat().st_mode | 0o111)


# -- Main Logic ---------------------------------------------------------------


def generate_marketplace_repo(
    target_dir: Path,
    name: str,
    owner_name: str,
    description: str,
    github_owner: str,
    add_plugins: list[str],
    dry_run: bool,
) -> int:
    """Generate the complete marketplace hub repository scaffold.

    Returns 0 on success, 1 on error.
    """
    # Validate marketplace name
    name_error = validate_name(name)
    if name_error:
        print(f"{RED}Error:{NC} {name_error}", file=sys.stderr)
        return 1

    # Validate plugin repos
    for repo in add_plugins:
        repo_error = validate_plugin_repo(repo)
        if repo_error:
            print(f"{RED}Error:{NC} {repo_error}", file=sys.stderr)
            return 1

    # Check target directory
    if target_dir.exists() and not target_dir.is_dir():
        print(f"{RED}Error:{NC} Target path exists but is not a directory: {target_dir}", file=sys.stderr)
        return 1
    if target_dir.exists() and any(target_dir.iterdir()):
        print(f"{RED}Error:{NC} Target directory is not empty: {target_dir}", file=sys.stderr)
        return 1

    # Build plugin entries
    plugins = [_plugin_entry(repo) for repo in add_plugins]

    print(f"{BOLD}Generating marketplace hub scaffold: {name}{NC}")
    print(f"  Target: {target_dir}")
    print(f"  Owner:  {owner_name} ({github_owner})")
    print(f"  Plugins: {len(plugins)}")
    if dry_run:
        print(f"  {YELLOW}(dry-run mode -- no files will be written){NC}")
    print()

    # 1. .claude-plugin/marketplace.json
    mj_data = _marketplace_json(name, owner_name, description, plugins)
    write_json(target_dir / ".claude-plugin" / "marketplace.json", mj_data, dry_run)

    # 2. README.md — route through the LOCAL template when github_owner is
    # empty (no remote, no badges, no workflow links).
    if github_owner:
        readme_content = _readme(name, description, github_owner, plugins)
    else:
        readme_content = _readme_local(name, description, plugins)
    write_file(target_dir / "README.md", readme_content, dry_run)

    # 3. .gitignore
    write_file(target_dir / ".gitignore", _gitignore(), dry_run)

    # 4 + 5. .github/workflows/ — only emitted in github mode. Local-only
    # marketplaces (no github_owner) skip CI scaffolding entirely.
    if github_owner:
        write_file(
            target_dir / ".github" / "workflows" / "validate.yml",
            _validate_workflow(),
            dry_run,
        )
        write_file(
            target_dir / ".github" / "workflows" / "update-catalog.yml",
            _update_catalog_workflow(name),
            dry_run,
        )
        write_file(
            target_dir / ".github" / "workflows" / "validate-readme-table.yml",
            _validate_readme_table_workflow(),
            dry_run,
        )

    # 6. scripts/update_catalog.py
    write_file(
        target_dir / "scripts" / "update_catalog.py",
        _update_catalog_script(name),
        dry_run,
    )

    # 6b. scripts/render_readme_table.py — emitted byte-for-byte from
    # templates/scripts/render_readme_table.py, the same file
    # setup_marketplace_automation.py copies. Emitted in LOCAL mode too: a local
    # marketplace has no CI, but its README carries the same generated block and
    # must have the script that rewrites it.
    renderer_path = target_dir / "scripts" / "render_readme_table.py"
    write_file(renderer_path, _renderer_source(), dry_run)
    make_executable(renderer_path, dry_run)

    # 7. cliff.toml
    write_file(target_dir / "cliff.toml", _cliff_toml(name, github_owner), dry_run)

    # 8. .githooks/pre-push — emit the LOCAL-mode hook when github_owner is
    # empty so local-path (relative string) plugin sources, which _readme_local
    # recommends, pass the pre-push validator. The hub-and-spoke hook rejects
    # any non-dict source and would block every commit in a local marketplace.
    pre_push_path = target_dir / ".githooks" / "pre-push"
    write_file(pre_push_path, _pre_push_hook(local=not github_owner), dry_run)
    make_executable(pre_push_path, dry_run)

    # Summary
    print()
    print(f"{GREEN}Marketplace hub scaffold generated successfully!{NC}")
    print()
    print("Next steps:")
    print(f"  1. cd {target_dir}")
    print("  2. git init && git config core.hooksPath .githooks")
    print("  3. Update plugin descriptions in .claude-plugin/marketplace.json")
    print("  4. git add .claude-plugin README.md && git commit -m 'feat: initial marketplace scaffold'")
    print(f"  5. gh repo create {github_owner}/{name} --public --source=. --push")
    print()
    print("After first push to GitHub (once the CI workflow has reported):")
    print("  # Apply the server-side ruleset that enforces CI as a required check")
    print("  uvx --from git+https://github.com/Emasoft/claude-plugins-validation \\")
    print(f"      cpv-setup-branch-rules {github_owner}/{name}")
    print()
    print("To add more plugins later:")
    print("  Edit .claude-plugin/marketplace.json and add entries to the plugins array.")
    print('  Each plugin source MUST be: {"source": "github", "repo": "owner/repo"}')
    print("  Then push -- the update-catalog workflow will regenerate README.md.")
    return 0


def main() -> int:
    """Parse arguments and run the generator."""
    parser = argparse.ArgumentParser(
        description="Generate a Claude Code marketplace hub repository scaffold.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  # Create an empty marketplace
  {cpv_run_command('generate_marketplace_repo.py')} ./my-marketplace \\
    --name my-marketplace --owner-name "My Org" \\
    --description "Curated Claude Code plugins" \\
    --github-owner my-org

  # Create with initial plugins
  {cpv_run_command('generate_marketplace_repo.py')} ./my-marketplace \\
    --name my-marketplace --owner-name "My Org" \\
    --description "Curated Claude Code plugins" \\
    --github-owner my-org \\
    --add-plugin my-org/plugin-a \\
    --add-plugin my-org/plugin-b

  # Preview without writing files
  {cpv_run_command('generate_marketplace_repo.py')} ./my-marketplace \\
    --name my-marketplace --owner-name "My Org" \\
    --description "Curated Claude Code plugins" \\
    --github-owner my-org --dry-run
""",
    )

    parser.add_argument(
        "target_dir",
        type=Path,
        help="Directory to create the marketplace scaffold in",
    )
    parser.add_argument(
        "--name",
        required=True,
        help="Marketplace name (kebab-case, e.g. 'my-plugins')",
    )
    parser.add_argument(
        "--owner-name",
        required=True,
        help="Owner display name (e.g. 'My Organization')",
    )
    parser.add_argument(
        "--description",
        required=True,
        help="Marketplace description",
    )
    parser.add_argument(
        "--github-owner",
        default="",
        help=(
            "GitHub username or org (e.g. 'my-org'). "
            "If empty, the marketplace is scaffolded in LOCAL-ONLY mode: "
            "no .github/workflows/, no badges, README routes through the "
            "local-only template. Useful for marketplaces that won't be "
            "published to GitHub (private dev catalogs, project-internal "
            "marketplaces, etc.)."
        ),
    )
    parser.add_argument(
        "--add-plugin",
        action="append",
        default=[],
        dest="add_plugins",
        metavar="OWNER/REPO",
        help="Add a plugin by GitHub owner/repo (repeatable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created without writing files",
    )

    args = parser.parse_args()

    return generate_marketplace_repo(
        target_dir=args.target_dir.resolve(),
        name=args.name,
        owner_name=args.owner_name,
        description=args.description,
        github_owner=args.github_owner,
        add_plugins=args.add_plugins,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
