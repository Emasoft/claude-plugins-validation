---
name: cpv-plugin-management
description: >
  Manage Claude Code plugins: install, validate, audit, enable, disable, search, doctor.
  Use when managing plugin lifecycle. Used dynamically via cpv-the-skills-menu (TRDD-478d9687).
user-invocable: false
---

# Plugin Management

## Overview

Scripts at `${CLAUDE_PLUGIN_ROOT}/scripts/` for the full plugin lifecycle.

## Prerequisites

- `uv` and `git` on PATH
- CPV plugin installed
- `gh` CLI (for remote/GitHub operations)

## Instructions

1. **Install**: `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/manage_plugin.py" ./plugin/ my-mkt`
2. **Update**: `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/manage_plugin.py" --update ./plugin-v2/ my-mkt`
3. **Uninstall**: `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/manage_plugin.py" --uninstall name@mkt`
4. **Enable/Disable**: `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/manage_plugin.py" --enable <plugin> [--scope local]`
5. **Validate** (launcher is the portable form — mandatory from the plugin cache; direct `validate_plugin.py` works only from a CPV dev checkout): `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" plugin ./plugin/`
6. **List/Search** (via launcher): `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" registry --list` or `--search <query>`
7. **Doctor** (via launcher; or direct for `--install-scanners`): `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" doctor [--verbose] [--fix]` — for `--install-scanners` (installs all 5 external security scanners + fclones), use `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/manage_doctor.py" --install-scanners`
8. **Bump version**: `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/bump_version.py" --patch|--minor|--major`

Smart plugin name resolution — accepts: `plugin-name`, `plugin-name@marketplace`, `plugin-name@owner/marketplace`.

Run `/reload-plugins` after install/update/uninstall/enable/disable done from the command line (the scripts or `claude plugin …`). An install, enable or disable made in the interactive `/plugin` menu takes effect when the menu closes and needs no reload (Claude Code v2.1.268+).

Copy this checklist and track your progress:
- [ ] Plugin installed/updated
- [ ] Validation passed
- [ ] Plugin enabled (user or local scope)
- [ ] `/reload-plugins` executed

## Output

- Status messages with color-coded severity
- Tables for list/search/marketplace queries
- Validation reports with severity counts and VALID/INVALID verdict

## Error Handling

| Error | Resolution |
|-------|------------|
| Plugin not found | Check name with `--list`, use full `name@marketplace` format |
| Validation fails | Fix ALL CRITICAL/MAJOR issues — MINOR/NIT don't block install |
| `ModuleNotFoundError: yaml` | Use `uvx --python '>=3.12' --with pyyaml --with pathspec python` outside CPV venv |
| Scope precedence issue | User `True` overrides local `False` — see [Detailed Commands](references/detailed-commands.md#scope-precedence) |

## Examples

**Install and validate:**
```bash
uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/manage_plugin.py" ./my-plugin/ my-marketplace
```

**Enable locally only:**
```bash
uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/manage_plugin.py" --enable my-plugin --scope local
```

## Resources

- [Detailed Commands](references/detailed-commands.md) — full command reference with all flags, scope precedence, remote plugins, creation/publishing
  > Local Install / Update / Uninstall · Enable / Disable (with smart name resolution and scope) · Validate (190+ rules) · Security Audit · List / Search / Doctor · Marketplace · Remote Plugins (GitHub marketplaces) · Version Bump · Creation & Publishing · Flags · Plugin Variables · Notes
  > Note: that reference shows the **direct** `validate_plugin.py ./plugin/` form, which works only from a CPV **dev checkout** (it imports `yaml` + sibling modules off `sys.path`). From the plugin cache use the launcher form in step 5 above (`remote_validation.py plugin ./plugin/`).
- [Hard-Won Lessons](references/hard-won-lessons.md) — 19 lessons from real publish runs
  > uvx --with pyyaml · gh secret --body flag · Update notify-marketplace.yml · MARKETPLACE_PAT env var · Strip ANSI codes · grep -oE not -oP · Standardize exit code 1 · author.email check · CI uv sync --extra dev · Update notify before push · Local dry-run · Verify CI after push · Checkov CKV2_ prefix · pytest exit code 5 · __init__.py no shebang · Repository field optional (non-blocking WARNING) · validate_marketplace paths · git config user setup · README sections required

## Token Optimization

Use LLM Externalizer MCP for bounded analysis. Pass file paths via `input_files_paths`.
