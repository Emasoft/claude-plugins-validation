---
name: cpv-standardize-plugin
description: >
  Audit and fix plugin/marketplace repos to match CPV standards.
  Use when standardizing or auditing repo structure. Used dynamically via cpv-the-skills-menu (TRDD-478d9687).
user-invocable: false
---

# Standardize Plugin / Marketplace

## Overview

Audits existing plugin or marketplace repositories against CPV standards and auto-fixes missing files, workflows, and hooks.

**Profile-aware.** The standardize flow first resolves the plugin's pipeline profile (`${CLAUDE_PLUGIN_ROOT}/scripts/cpv_pipeline_profile.py`'s `resolve_pipeline_profile()` — manifest `cpv.pipeline_profile` overrides; fails safe to `standard`), then generates/expects the PROFILE-APPROPRIATE templates. Do NOT migrate a non-standard plugin to the plain standard shape: a **remote-validation** plugin keeps its remote `cpv-remote-validate` gate (no re-vendored validators), a **submodule-build** plugin keeps its build-source submodule + shipped `bin/` and submodule-aware `publish.py`, and a **binary-release** plugin keeps its SHA-pinned, least-privilege build/release workflow (SHA256SUMS + build matrix). The profile is a SELECTOR not a SUPPRESSOR — drift findings still fire against the profile's canon.

## Prerequisites

- `uv` on PATH
- CPV plugin installed
- Target repository accessible on disk

## Instructions

1. **Audit a Plugin**:
   ```bash
   uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" standardize <plugin-path> [--report report.md]
   ```
   Checks: 190+ validation rules, pipeline readiness, file inventory, .gitignore, README badges.

2. **Fix a Plugin** (generates missing files, does NOT modify existing code):
   ```bash
   uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" standardize <plugin-path> --fix [--dry-run]
   ```

3. **After --fix**, manually fix remaining issues:
   - **The skills menu is the user's choice** (owner order 2026-12-16). Ask which canon to implement, never pick for them: **publishing only** (`--no-skills-menu`, touches no agent, no menu, no roster, also under `--force-templates`) or **publishing plus the skills menu** (`--skills-menu`, or `--force-templates` alone for the upgrade verb). The second ALWAYS creates or updates BOTH the menu and its expert-agent roster in one pass: ALL agents are migrated to cpv-the-skills-menu (each agent's frontmatter `skills:` is rewritten to `[cpv-the-skills-menu]`, every other field preserved, and the mandatory dynamic-loading instruction is inserted into its body), a per-plugin `skills/cpv-the-skills-menu/SKILL.md` catalog is created if absent (reusing the scaffold generator so it is byte-identical), and the roster section lists every agent with its exact spawn name and the model and effort from its own frontmatter. A menu that already exists gets its roster updated (new agents added, drifted cells fixed, vanished agents dropped; prose cells kept). The migration is idempotent and skips + reports any agent file lacking YAML frontmatter. New roster rows arrive with stage `unclassified`: finish them with `/cpv-add-expert-agents-to-skill-menu <plugin-path>` (expert agent `cpv-skills-menu-agent`). See the `cpv-the-skills-menu-create` skill for the canonical rewrite rules. Plain `--fix` never touches an agent.
   - **Markdown-poison guardrail**: after editing any `.md`, reword a line-start `#` / `+ ` / `* ` prose continuation (markdownlint MD018/MD004 NIT blocks `--strict`).
   - **A stale publisher shows up as a `Publisher canon` WARN in the audit** (card DHS29QYD): `scripts/publish.py` is older than this CPV's canon, has no canon label, is labelled current but lacks functions the canon defines (partial migration), or could not be compared. Fix it with `--force-templates` (add `--no-skills-menu` for publishing only) after a diff preview that lists every file it would move to `scripts_dev/` (a plugin that calls one needs that call fixed first) and the user's go-ahead. It keeps the old file as `.bak`, moves legacy pipeline scripts to `scripts_dev/` and, without `--no-skills-menu`, migrates the agents. A publisher newer than this CPV is a PASS (update CPV instead).
   - .gitignore gaps, SKILL.md missing Nixtla sections, README badges, MINOR/NIT issues
   - Pre-push hook blocks on CRITICAL, MAJOR, MINOR, NIT — only WARNINGs pass
   - **Empirical-loading-bugs MAJORs** (added 2026-04-18) need manual fixes — see `skills/cpv-canonical-pipeline/references/detailed-standard.md` "Empirical Validation Rules":
     - `agents` field with folder paths → list specific `.md` files instead
     - `hooks: "./hooks/hooks.json"` → remove the field (default file auto-loads) or point at non-default path
     - MCP/LSP same server name in 2 sources → consolidate into one source per name
   - **Layout C consistency findings** (when both `plugin.json` and `marketplace.json` exist at the repo root):
     - `plugin.json.name` ≠ marketplace self-entry name → align both
     - `plugin.json.version` ≠ marketplace self-entry version → align (publish.py should bump both atomically)
     - Self-entry source ≠ `"./"` → set to `"./"`
   - **Current pipeline standards** — load `cpv-fix-validation` skill's `pipeline-migration.md` for the full conversion recipes:
     - §1 dangling script refs · §2 lint engine consolidation · §3 cross-platform Python (bash → Python, os.path → pathlib, hook commands) · §4 idempotent publish.py · §5 input sanitization (no shell=True; regex-validate every CLI flag / env-var / JSON field at the boundary)

Copy this checklist and track your progress:
- [ ] Audit report reviewed
- [ ] `--fix` applied
- [ ] **For runs that include the skills menu** (`--skills-menu`, or `--force-templates` without `--no-skills-menu`): every agent migrated to cpv-the-skills-menu (frontmatter `skills:` → `[cpv-the-skills-menu]` + dynamic-load body instruction), `skills/cpv-the-skills-menu/SKILL.md` present, AND its expert-agent roster in step (`cpv_agent_roster.py --plugin <path> --check` exits 0, no `unclassified` row) — see the `cpv-the-skills-menu-create` and `cpv-add-expert-agents-to-skill-menu` skills
- [ ] Remaining issues fixed manually
- [ ] Re-validation passed
- [ ] **For migration runs (`/cpv-upgrade-plugin`)**: the 87-check matrix in the repo-root `references/canonical-pipeline-migration-checklist.md` (NOT inside this skill dir) returns exit 0 (every BLOCKER + MAJOR passes), AND a real `publish.py --patch` + `gh run watch --exit-status` returned green CI on the resulting tag. See the repo-root `agents/cpv-plugin-fixer-agent.md` "Pre-completion verification (REQUIRED)". Closes [issue #21 ask #1](https://github.com/Emasoft/claude-plugins-validation/issues/21).

4. **Audit/Fix a Marketplace**:
   ```bash
   uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" standardize_marketplace <path> [--fix] [--dry-run]
   ```

## Output

- Audit report listing all standard files: present, missing, or needs update
- After `--fix`: generated files (workflows, hooks, cliff.toml, .python-version, badge markers)
- Exit code 1 after `--fix` is expected if warnings remain

## Error Handling

| Error | Resolution |
|-------|------------|
| `standardize exit code 1` | Expected after --fix if warnings remain — fix manually |
| Missing `plugin.json` | Target is not a plugin — check path |
| `ModuleNotFoundError: yaml` | Use `uvx --python '>=3.12' --with pyyaml --with pathspec python` |

## Examples

**Audit:**
```bash
uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" standardize ./my-plugin/
```

**Fix and re-validate:**
```bash
uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" standardize ./my-plugin/ --fix
uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/remote_validation.py" plugin ./my-plugin/ --strict
```

## Resources

- [Pipeline Rules](references/pipeline-rules.md) — mandatory rules for all plugin operations
  > Pre-Push Hook: The Quality Gate · Fix-All Mandate · Running CPV Scripts · Processing Validation Output · GitHub Secrets · CI Workflow Dependencies · Superseded validate.yml Removal · Marketplace Notification · All Scripts Are Python · Binary Plugins · README Requirements · Pre-Publish Local Dry-Run · Post-Push CI Verification · Generated-Pipeline Reliability Contract (v2.134.0 — CPV ref pinned, integrity-skip + timeout, `Test` aggregate gate, notify no-op without secret, "done" = green CI) · Mega-Linter Configuration · Copy-paste Gate Parity: `.jscpd.json` · Common Fixes Reference
- [Parallel scanning (v2.103.0+)](../cpv-canonical-pipeline/references/parallelism.md) — `cpv-standardize-plugin` re-runs validators after every fix; the v2.103.0+ rewrite makes each `validate_plugin` pass ~11.6× faster, so multi-iteration audits cost a fraction of pre-rewrite
  > Table of contents · Performance summary · Environment knobs (disable selectively for debugging) · Scaffolded plugins (created via `cpv-create-plugin` / `cpv-setup-plugin-repo`) · Batch commands (`cpv-batch-*`) · Remote validation (`cpv` remote-mode + scaffolded `publish.py`) · When to disable parallelism · Fork safety — never fork a multithreaded process · See also

## Token Optimization

Use `mcp__plugin_llm-externalizer_llm-externalizer__*` tools for bounded analysis. Pass file paths via `input_files_paths`.
