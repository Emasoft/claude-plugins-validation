---
name: cpv-the-skills-menu
description: "Agent-facing à-la-carte menu of every claude-plugins-validation (CPV) skill, agent, and script: classifies a plugin-quality request — validate, security-scan, fix, cache-optimize, create, publish, marketplace, manage, semantic-grade — and routes it to the right tool. Use when a request mentions CPV, the CPV skills menu, or validating / fixing / publishing / scanning / cache-optimizing a plugin and the exact tool is unchosen. Trigger with 'read the CPV skills menu', 'use CPV to <task>', or Skill(claude-plugins-validation:cpv-the-skills-menu). Also the runtime catalog CPV agents consult (TRDD-478d9687)."
user-invocable: true
---

# cpv-the-skills-menu — universal CPV router + catalog

## Overview

CPV has **two menus for two audiences**: humans get `/cpv-main-menu` — a real
interactive numbered menu rendered post-turn by the `claude-menu-system` Stop
hook (zero token cost); **agents and any routing Claude get THIS skill** — not a
rendered menu, just a plain readable document offering **every CPV skill, agent
and script à la carte**. Read it, pick what the task needs, invoke it.

It is also the runtime catalog CPV's own agents load skills from on
demand (TRDD-478d9687), for one plugin or a whole fleet. It lists the plugin's
**expert agents by stage** (creation, validation, diagnosis, fixing, security,
publishing, evaluation) with their use cases, exact spawn names, and the model
and effort each one is pinned to: see [Expert agents by stage](#expert-agents-by-stage).

## Instructions

How to route a free-form request, autonomously:

1. **Classify** the request into exactly one row of the
   [Intent → Action table](#intent--action-table). When the request is
   broad ("check my plugin"), default to **validate** first, then offer
   to fix.
2. **Execute** the mapped action — load the skill with `Skill()`, run
   the `uvx` script, or dispatch the specialist agent. To dispatch an agent, take its exact
   `subagent_type`, model and effort from [Expert agents by stage](#expert-agents-by-stage).
   **Chain** when the table says so (e.g. validate → fix).
3. **Never hand-edit to fix findings.** CPV ships fixer agents
   (`cpv-plugin-fixer-agent`, `cpv-marketplace-fixer-agent`, `cpv-cache-optimizer-agent`) that
   know the per-rule remediation recipes; hand-rolling one drifts from the rules.
4. **Fleet → batch.** For more than one plugin (a marketplace, a list, an
   `@listfile`), prefer the `/cpv-batch-*` family — it fans out parallel
   workers from one message.
5. **Surface** the downstream result (severity counts + report path), or
   chain into the next step.

## Intent → Action table

Every "Claude Code" cell runs in a session with CPV installed. Every
"Standalone (uvx)" cell runs from a terminal with **no install** (needs
[uv](https://docs.astral.sh/uv/); prefix with
`uvx --from git+https://github.com/Emasoft/claude-plugins-validation --with pyyaml cpv-remote-validate`).

| # | I want to… | Do this (Claude Code) | Standalone (uvx) |
|---|---|---|---|
| 1 | **Validate a whole plugin** (structure, hooks, skills, security, compat, quality — 20 validators) | Dispatch `cpv-plugin-validator-agent`, or `Skill(claude-plugins-validation:cpv-plugin-validation-skill)` | `… plugin /path` |
| 2 | **Validate one skill** (SKILL.md frontmatter, sections, description quality) | Dispatch `cpv-skill-validation-agent`, or `Skill(claude-plugins-validation:cpv-skill-validation-skill)` | `… skill /path --strict` |
| 3 | **Validate an agent / command / hook / MCP / LSP** | Dispatch `cpv-plugin-validator-agent` (covers all components) | `… agent /path` · `… command /path` · `… hook /path` · `… mcp /path` · `… lsp /path` |
| 4 | **Security-scan a plugin** (5 external scanners — trufflehog, cc-audit, tirith, semgrep, Cisco — + native skillaudit) | Dispatch `cpv-plugin-validator-agent` (runs the full security pipeline), or fleet-wide `Skill(claude-plugins-validation:cpv-batch-security-audit)` | `… security /path` |
| 5 | **Security-scan BEFORE installing** an untrusted plugin / skill / marketplace | `/cpv-pre-install-scan <target>` (sandboxed; never writes to the plugin cache) | `… security <github-url-or-path>` |
| 5b | **Full READ-ONLY scan of one folder or repo** (structure, rules, security, leaks, cache; no fixes) | `/cpv-validate-plugin-folder [path-or-url]`, or `Skill({skill: "claude-plugins-validation:cpv-validate-plugin-folder"})` | `… plugin /path` + `… security /path` |
| 6 | **Fix validation findings in a plugin** (mechanical per-rule remediation) — **do NOT hand-edit** | Dispatch `cpv-plugin-fixer-agent` (validate → fix loop), or fleet-wide `/cpv-batch-fix` · `/cpv-batch-validate-and-fix` | — (fixing needs write access; run in Claude Code) |
| 7 | **Fix marketplace findings / migrate marketplace layout** (A ⇄ B ⇄ C) | Dispatch `cpv-marketplace-fixer-agent`, or `Skill(claude-plugins-validation:cpv-migrate-marketplace-architecture)` | — |
| 8 | **Devitalize security threats** (rewrite execution-class code to provably-inert data; never suppresses a rule) | Dispatch `cpv-plugin-devitalizer-agent` (scan → devitalize → re-scan; flags load-bearing code) | — (needs write access) |
| 9 | **Prevent leaks & harden a plugin** (redact / runtime-read secrets, add missing safeguards; never suppresses a rule) | Dispatch `cpv-plugin-leaks-preventer-agent` (scan → redact/harden → re-scan) | — (needs write access) |
| 10 | **Optimize prompt cache** (CA-01..CA-07) | Audit: `Skill(claude-plugins-validation:cpv-cache-validation-skill)` or `/cpv-batch-caching-audit`. Fix: dispatch `cpv-cache-optimizer-agent` or `/cpv-batch-caching-optimize` | `… cache /path` (audit only) |
| 11 | **Create a new plugin / marketplace / skill / agent / command / hook / MCP** | Dispatch `cpv-plugin-creator-agent`, or `Skill(claude-plugins-validation:cpv-create-plugin)` · `Skill(…:cpv-scaffold-skill)` · `…:cpv-scaffold-agent` · `…:cpv-scaffold-command` · `…:cpv-add-hook` · `…:cpv-register-mcp` | — |
| 12 | **Publish a plugin to GitHub + add it to a marketplace** | Dispatch `cpv-plugin-creator-agent` (scaffolds repo + CI/CD + publishes), or chain `Skill(…:cpv-setup-plugin-repo)` → `Skill(…:cpv-setup-github-marketplace)` → `Skill(…:cpv-link-plugin-marketplace)` → `Skill(…:cpv-publish-to-marketplace)` | — |
| 13 | **Bring an old plugin up to the current CPV pipeline standard** | Dispatch `cpv-plugin-creator-agent`, or `Skill(claude-plugins-validation:cpv-standardize-plugin)` / `Skill(…:cpv-canonical-pipeline)` | `… standardize /path` |
| 14 | **Manage installed plugins** (install / update / enable / disable / list / search / health-check) | Dispatch `cpv-plugin-manager-agent`, or `Skill(claude-plugins-validation:cpv-plugin-management)` | `… doctor` (health-check only) |
| 15 | **Deep diagnostic** (all scanners + pipeline-staleness + cross-platform + marketplace-registration + cache-sync) | Dispatch `cpv-plugin-diagnoser-agent`; for `.claude/` scope (user / project / local) `/cpv-batch-scope-diagnose` | `… doctor` |
| 16 | **AI-grade quality** (descriptions that won't trigger, unclear instructions, workflows with no exit) — **expensive, opt-in** | Dispatch `cpv-semantic-validator-agent` (warns about 10–50× token cost first) | — (needs Opus) |
| 17 | **Do the same op across many plugins** (a marketplace / list / `@listfile`) | The `/cpv-batch-*` family — validate, security-audit, caching-audit/optimize, fix, validate-and-fix, full-scan-and-fix, scope-diagnose/fix | most aliases accept a `--marketplace <spec>` |
| 18 | **Just show me an interactive numbered menu** | `/cpv-main-menu` (human picks a number; zero-token Stop-hook render) | — |
| 19 | **Hand the whole free-form request to one autonomous worker** (isolated context; keeps yours clean, returns a report path) | `Agent(subagent_type: "cpv-agent", prompt: "<request, verbatim>")` | — |
| 20 | **Fix a compiled-component plugin that tracks regenerable content or lacks its tracked source** — untrack deps/caches/intermediates, commit the compile source under `src/` and the built binaries in `bin/` (the `RC-TRACKED-REGENERABLE` / `RC-BIN-WITHOUT-SRC` remediation) | Dispatch `cpv-plugin-fixer-agent`; recipe: `cpv-fix-validation/references/ship-binary-only-fixes.md` (for a source extracted under the retired canon, `Skill(claude-plugins-validation:cpv-strip-dev-submodules)` `--restore`) | — (needs write access) |
| 21 | **ONE agent + the skills it REACHES** — validate, security-scan, convert, or cost-compare variants | `agent --closure` · `agent-security` · `convert_agent.py --to <mode>` · `agent-eval` | same |
| 22 | **Add or refresh the expert-agent roster in a plugin's skills menu** (new, renamed, re-pinned or missing agents) | `/cpv-add-expert-agents-to-skill-menu <plugin path>` — forks `cpv-skills-menu-agent`; with `--check` it only reports. Calls row 23 first when the plugin has no menu | `… <path> --check` |
| 23 | **Create or migrate a plugin's skills menu** (agents load skills dynamically; the expert-agent roster is added by default) | `/cpv-the-skills-menu-create <plugin path>` — forks `cpv-skills-menu-agent` | — |

## Scripts à la carte (no install, no tokens)

Pick one raw validator for a focused check: pass the alias as the first
arg to `cpv-remote-validate` (standalone) or `remote_validation.py
<alias> <target>` (in the plugin cache). The aliases are the ones in the
**Standalone (uvx)** column above — `plugin` · `skill` · `agent` ·
`command` · `hook` · `mcp` · `lsp` · `rules` · `security` · `telemetry` ·
`scoring` · `docs` · `encoding` · `xref` · `enterprise` · `cache` ·
`marketplace` · `settings-marketplace` · `local-scope` · `project-scope`
· `standardize` · `doctor` · `lint`. Full help: `cpv-remote-validate
--help`. Management (lifecycle, no validation) is reached via the
`cpv-plugin-manager-agent` or `Skill(claude-plugins-validation:cpv-plugin-management)`.

## Prerequisites

- The Skill tool is available (CPV agents declare no `tools:` field, so inherit it; a main-session Claude has it natively).
- A clear task statement (intent + target) so the right row can be picked.

## Plugin Skills (full catalog)

All entries are invoked as `Skill({skill: "claude-plugins-validation:<name>"})`;
per-skill inputs and return contracts are in
[skills-catalog](references/skills-catalog.md).

| # | Domain | Skills |
|---|--------|--------|
| 1 | Validate / diagnose | `cpv-plugin-validation-skill`, `cpv-skill-validation-skill`, `cpv-cache-validation-skill`, `cpv-semantic-validation-skill` |
| 2 | Fix / migrate | `cpv-fix-validation`, `cpv-fix-marketplace-validation`, `cpv-migrate-marketplace-architecture`, `cpv-canonical-pipeline`, `cpv-batch-fix-protocol`, `cpv-deterministic-codemod`, `cpv-marketplace-authoring-contract`, `cpv-devitalize-threats`, `cpv-harden-and-redact` |
| 3 | Scaffold / build | `cpv-standardize-plugin`, `cpv-create-plugin`, `cpv-setup-plugin-repo`, `cpv-setup-github-marketplace`, `cpv-setup-marketplace-auto-notification`, `cpv-link-plugin-marketplace`, `cpv-pack-components`, `cpv-add-component-to-plugin`, `cpv-add-dependency`, `cpv-add-hook`, `cpv-register-mcp`, `cpv-scaffold-agent`, `cpv-scaffold-command`, `cpv-scaffold-skill`, `cpv-create-mono-agent`, `cpv-create-micro-agents-workflow` |
| 4 | Publish / release | `cpv-strip-dev-submodules`, `cpv-refresh-readme`, `cpv-bump-version`, `cpv-show-version`, `cpv-publish-to-marketplace` |
| 5 | Routing / UX | `cpv-plugin-management`, `cpv-main-menu-skill`, `cpv-the-skills-menu-create`, `cpv-add-expert-agents-to-skill-menu` |
| 6 | Batch / fleet (TRDD-3dcbb37c) | `cpv-batch-validate`, `cpv-batch-security-audit`, `cpv-batch-caching-audit`, `cpv-batch-caching-optimize`, `cpv-batch-fix`, `cpv-batch-validate-and-fix`, `cpv-batch-full-scan-and-fix` |
| 7 | Scope-aware diagnostics (TRDD-a175f78d) | `cpv-batch-scope-diagnose`, `cpv-batch-scope-fix`, `cpv-batch-scope-diagnose-and-fix` |
| _ | _ | `verification-before-completion` — Iron Law — no completion claim without fresh verification evidence. |

## Expert agents by stage

Any main agent can spawn every agent below with the Agent tool: set `subagent_type` to the exact string in the last column. Spawning by name applies the model and effort pinned in the agent's own frontmatter (the Model and Effort columns). They are the minimum judged enough to do that agent's job without errors, read from its work, not measured live; run `/cpv-evaluate-agent-variants` to measure them. Pass a `model` override only to escalate after a failure, never to save cost on a harder job. Choose by Stage and Use cases, and read Not for before you spawn.

<!-- cpv-agents-start -->
| Stage | Agent | Use cases | Not for | Model | Effort | Spawn with (exact `subagent_type`) |
|---|---|---|---|---|---|---|
| Create and publish | `cpv-plugin-creator-agent` | Scaffold a new plugin or marketplace repository with CI/CD and git hooks, publish it, and watch GitHub CI to green | Fixing or validating an existing plugin | sonnet | medium | `Agent(subagent_type="claude-plugins-validation:cpv-plugin-creator-agent")` |
| Validate | `cpv-plugin-validator-agent` | Run the plugin validator and return the severity table and the report path | Fixing findings; semantic review | haiku | low | `Agent(subagent_type="claude-plugins-validation:cpv-plugin-validator-agent")` |
| Validate | `cpv-skill-validation-agent` | Run the skill validator on one skill and return the severity table and the report path | Fixing findings; semantic review | haiku | low | `Agent(subagent_type="claude-plugins-validation:cpv-skill-validation-agent")` |
| Diagnose | `cpv-doctor-agent` | Diagnose design correctness: plugin shape, command coverage, skill invocability, conflicts, manifest and marketplace consistency | Applying fixes | sonnet | medium | `Agent(subagent_type="claude-plugins-validation:cpv-doctor-agent")` |
| Diagnose | `cpv-plugin-diagnoser-agent` | Deep audit with the external security scanners, pipeline staleness, marketplace registration and cache-versus-GitHub sync | Fixing; a quick validity check (use the validator) | sonnet | medium | `Agent(subagent_type="claude-plugins-validation:cpv-plugin-diagnoser-agent")` |
| Fix | `cpv-plugin-fixer-agent` | Run validate, fix, re-validate until the plugin is clean; migrate a plugin to the publishing canon and publish it | Marketplace repositories; a single one-line edit | sonnet | high | `Agent(subagent_type="claude-plugins-validation:cpv-plugin-fixer-agent")` |
| Fix | `cpv-marketplace-fixer-agent` | The same loop for a marketplace repository, including layout A, B and C migration | Fixing a plugin (use cpv-plugin-fixer-agent) | sonnet | high | `Agent(subagent_type="claude-plugins-validation:cpv-marketplace-fixer-agent")` |
| Fix | `cpv-cache-optimizer-agent` | Fix prompt-cache invalidation patterns CA-01 to CA-07 and make broader cache-aware improvements | General validation or fixes | sonnet | high | `Agent(subagent_type="claude-plugins-validation:cpv-cache-optimizer-agent")` |
| Secure | `cpv-plugin-devitalizer-agent` | Turn execution-class security findings into provably inert data without suppressing any rule | Load-bearing code or verified live secrets: it flags them instead | sonnet | high | `Agent(subagent_type="claude-plugins-validation:cpv-plugin-devitalizer-agent")` |
| Secure | `cpv-plugin-leaks-preventer-agent` | Remove exposed secrets and add missing safeguards: safe parsing, input sanitization, an injection pre-scan | Execution-class findings (use cpv-plugin-devitalizer-agent) | sonnet | high | `Agent(subagent_type="claude-plugins-validation:cpv-plugin-leaks-preventer-agent")` |
| Evaluate | `cpv-semantic-validator-agent` | AI-grade skill and agent quality: trigger quality, instruction clarity, examples, AI-layer security | Routine validation: it costs 10 to 50 times the tokens of the scripts | opus | high | `Agent(subagent_type="claude-plugins-validation:cpv-semantic-validator-agent")` |
| Manage | `cpv-plugin-manager-agent` | Install, uninstall, validate and search plugins and marketplaces; bulk operations | Authoring or fixing a plugin | sonnet | medium | `Agent(subagent_type="claude-plugins-validation:cpv-plugin-manager-agent")` |
| Manage | `cpv-skills-menu-agent` | Create or update a plugin's skills menu and its expert-agent roster | Validating or fixing a plugin | sonnet | medium | `Agent(subagent_type="claude-plugins-validation:cpv-skills-menu-agent")` |
| General | `cpv-agent` | A free-form request to use CPV: it picks the right skill, agent or script and chains the steps | One bounded edit (use cpv-spark-agent) | sonnet | medium | `Agent(subagent_type="claude-plugins-validation:cpv-agent")` |
| General | `cpv-spark-agent` | One bounded change to one file or symbol; one leg of a fan-out | Multi-file work or judgement-heavy fixes | haiku | medium | `Agent(subagent_type="claude-plugins-validation:cpv-spark-agent")` |
<!-- cpv-agents-end -->

## Invocation rules

- **Namespace skills.** Always `claude-plugins-validation:<name>`.
- **One skill at a time.** Don't load another until the first returns.
- **Don't re-implement.** If a script or agent does the job, use it.
- A skill description saying "Loaded by `<agent>`" is advisory — any agent or routing Claude can invoke any skill.

## Output

This menu returns nothing — the chosen downstream tool produces the output:

- Validation / security → severity counts + report path.
- Fix → `[DONE]` / `[BLOCKED]` / `[BATCH_REQUIRED]` one-line summary.
- Scaffold / create → list of created files.
- Publish → published version + release URL.

## Error Handling

- **Unknown skill name** → the `Skill` tool errors; re-check it against the [Plugin Skills](#plugin-skills-full-catalog) table (CPV skills are always namespaced `claude-plugins-validation:<name>`).
- **Ambiguous intent** (fits no row, or several) → default to **validate** first, report findings, then offer the matching fix/optimize/publish step.
- **Standalone script refuses to run** from the plugin cache → blocked by design; use `cpv-remote-validate <alias> <target>` or `remote_validation.py <alias> <target>`.
- **No write access** (URL / read-only target) → fix/scaffold/publish rows cannot run; fall back to a read-only row (validate / security-scan / cache-audit) and report.

## Examples

```yaml
# "use CPV to security-scan my plugin"
Agent(subagent_type: "cpv-plugin-validator-agent",
      prompt: "Run the full security pipeline on /path/to/plugin; report severity counts + report path.")

# "fix the validation errors" — NEVER hand-edit; dispatch the fixer
Agent(subagent_type: "cpv-plugin-fixer-agent",
      prompt: "Validate /path/to/plugin, verify false positives, fix every real finding, re-validate clean.")
```

## Resources

- [skills-catalog](references/skills-catalog.md) — full per-skill table with inputs + return contracts.
  > Validation / diagnostic skills · Fix / migration skills · Scaffold / build skills · Publish / release skills · Routing / UX skills · Batch / fleet skills · Scope-aware diagnostics · Invocation pattern
