---
name: cpv-setup-plugin-repo
description: >
  Create and configure Claude Code plugin GitHub repositories with CI/CD, hooks, and marketplace notification.
  Use when setting up a new plugin repo. Used dynamically via cpv-the-skills-menu (TRDD-478d9687).
tags:
  - plugin
  - github
  - setup
  - ci-cd
user-invocable: false
---

# Setup Plugin Repository

## Overview

Creates a Claude Code plugin GitHub repo with CI/CD, git hooks, and marketplace notification.

## Prerequisites

- `gh` CLI authenticated, `git`, `uv`, and `uvx` on PATH
- GitHub PAT with `repo` scope (optional, for marketplace)

Note: the CPV validator is fetched remotely from GitHub via `uvx`. Downstream
plugins do NOT vendor `scripts/validate_plugin.py` — the canonical pipeline
runs `cpv-remote-validate plugin . --strict` which pulls the current CPV
release automatically.

## Instructions

1. **Create GitHub repo**: `gh repo create <owner>/<name> --public --clone`, then `cd` into it
2. **Initialize plugin**: create standard files from plugin-repo-templates (see Resources)
3. **(Layout C only) Add self-marketplace**: also create the marketplace manifest with a single self-entry, source `"./"`. Both manifests share the same `name` and `version`.
4. **Install workflows**: copy `ci.yml` and `release.yml` from plugin-workflows. Skip `notify-marketplace.yml` for Layout B/C (no separate marketplace repo).
5. **Install git hooks**: `uv run python scripts/publish.py --install-hook`
6. **Configure marketplace** (Layout A only): `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/set_marketplace_pat.py" <owner>/<repo>`. Skip for B/C.
7. **Validate**: `uvx --from git+https://github.com/Emasoft/claude-plugins-validation --with pyyaml cpv-remote-validate plugin . --strict`. Layout C also runs `validate_marketplace.py --strict` for name/version sync.
8. **Commit and push**: stage, commit "Initial plugin scaffold", push to `main`

Copy this checklist and track your progress:

- [ ] Create GitHub repo
- [ ] Initialize plugin structure
- [ ] (Layout C) Add self-marketplace manifest
- [ ] Install CI/CD workflows (skip notify-marketplace.yml for B/C)
- [ ] Install git hooks
- [ ] Configure marketplace notification (Layout A only)
- [ ] Validate (plugin + marketplace for Layout C)
- [ ] Commit and push

## Output

Report: repo URL, VALID/INVALID + severity counts, installed workflows/hooks, skipped steps.

## Error Handling

| Error | Resolution |
|-------|------------|
| `gh auth` fails | `gh auth login` and retry |
| Repo exists | Ask user: clone or new name |
| Unfilled placeholders | Re-read templates, fill `<placeholder-for-...>` values |
| INVALID validation | Fix ALL issues (CRITICAL, MAJOR, MINOR, NIT), re-validate |
| No PAT | Skip marketplace, warn user |

## Examples

**Input:** `Plugin: my-plugin | Owner: my-org`
**Output:** `[DONE] Repo: github.com/my-org/my-plugin | VALID | Hooks: pre-push | Marketplace: ok`

## Resources

- [Plugin Repo Templates](references/plugin-repo-templates.md)
  > plugin.json Template · pyproject.toml Template · .gitignore Template · README.md Template · Placeholder Reference
- [Plugin Workflows](references/plugin-workflows.md)
  > ci.yml -- Consolidated CI (lint + validate + test) · release.yml -- GitHub Release on Tag · notify-marketplace.yml -- Marketplace Notification · Placeholder Reference · Setup Instructions
- [Plugin Hooks and Scripts](references/plugin-hooks-and-scripts.md)
  > pre-push Hook Template · publish.py Pipeline Template · setup_git_hooks.py Template · Placeholder Reference
- [Plugin Binary Builds](references/plugin-binary-builds.md)
  > When to Add a Build Phase · Source/Binary Separation · build-binaries.yml — Cross-Platform Compilation Workflow (FALLBACK) · Binary Distribution Pattern · Platform Detection Wrapper · Extending the Python Pre-Push Hook · Extending publish.py for Binary Builds · Extending ci.yml for Binary Builds · Cargo Release Profile (Rust Optimization) · Placeholder Reference
- [Pipeline Rules](references/pipeline-rules.md)
  > Pre-Push Hook: The Quality Gate · Fix-All Mandate · Running CPV Scripts · Processing Validation Output · GitHub Secrets · CI Workflow Dependencies · Superseded validate.yml Removal · Marketplace Notification · All Scripts Are Python · Binary Plugins · README Requirements · Pre-Publish Local Dry-Run · Post-Push CI Verification · Generated-Pipeline Reliability Contract (v2.134.0 — CPV ref pinned, integrity-skip + timeout, `Test` aggregate gate, notify no-op without secret, "done" = green CI) · Mega-Linter Configuration · Copy-paste Gate Parity: `.jscpd.json` · Common Fixes Reference
- [v2.1.80+ Plugin Features](references/v2-1-80-features.md)
  > Monitor tool · userConfig (plugin.json) · channels (plugin.json) · CLAUDE_PLUGIN_OPTION_<KEY> env vars · Inline marketplace (settings.json) · managed-settings.d/ drop-in directory · Plugin skill `name` field (v2.1.98)
- [Parallel scanning (v2.103.0+)](../cpv-canonical-pipeline/references/parallelism.md) — scaffolded plugins inherit the CPV ~11.6× speedup via the `uvx --from git+...` remote-mode in their generated `ci.yml` / `release.yml` / `publish.py`; no template re-scaffold needed when upstream CPV ships new parallelism wins
  > Table of contents · Performance summary · Environment knobs (disable selectively for debugging) · Scaffolded plugins (created via `cpv-create-plugin` / `cpv-setup-plugin-repo`) · Batch commands (`cpv-batch-*`) · Remote validation (`cpv` remote-mode + scaffolded `publish.py`) · When to disable parallelism · Fork safety — never fork a multithreaded process · See also

## Token Optimization

Use LLM Externalizer MCP for template analysis to save context tokens.
