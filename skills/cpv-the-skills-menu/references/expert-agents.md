# Expert agents by stage

## Table of Contents

- [How to spawn an expert](#how-to-spawn-an-expert)
- [Roster](#roster)

## How to spawn an expert

Any main agent can spawn every agent below with the Agent tool: set `subagent_type` to the exact string in the last column. Spawning by name applies the model and effort pinned in the agent's own frontmatter (the Model and Effort columns). They are the minimum judged enough to do that agent's job without errors, read from its work, not measured live; run `/cpv-evaluate-agent-variants` to measure them. Pass a `model` override only to escalate after a failure, never to save cost on a harder job. Choose by Stage and Use cases, and read Not for before you spawn.

## Roster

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
