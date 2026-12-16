---
name: cpv-add-expert-agents-to-skill-menu
description: "Add the expert-agent roster to a plugin's skills menu, or bring it back in step. The roster lists every agent of the plugin by stage with its use cases, what it is not for, its exact spawn name, and the model and effort pinned in its frontmatter, so any main agent knows which expert to spawn and how. Creates the whole skills menu first when the plugin has none (through cpv-the-skills-menu-create); otherwise checks for new, missing, renamed or re-pinned agents and fixes only the roster. Trigger with /cpv-add-expert-agents-to-skill-menu <plugin path> or when asked to add, refresh or check the expert agents in a plugin's skills menu."
user-invocable: true
context: fork
agent: claude-plugins-validation:cpv-skills-menu-agent
background: false
argument-hint: "<plugin path> [--check]"
---

# cpv-add-expert-agents-to-skill-menu — expert-agent roster for any plugin's skills menu

## Overview

A plugin's skills menu (`skills/<prefix>-the-skills-menu/SKILL.md`) tells every main agent which skills the plugin has. This skill adds the same for the plugin's expert agents: a section in the menu that links the file `expert-agents.md` in the `references` folder of the menu skill, where one table, between `<!-- cpv-agents-start -->` and `<!-- cpv-agents-end -->`, has a row per agent: Stage, Agent, Use cases, Not for, Model, Effort, and the exact `subagent_type` string to spawn it with.

Model and effort are copied from each agent's own frontmatter by `${CLAUDE_PLUGIN_ROOT}/scripts/cpv_agent_roster.py`, never typed by hand, so the menu cannot promise a model the agent does not pin. Stage, Use cases and Not for are written by the expert agent that runs this skill, `cpv-skills-menu-agent`, from the agent files.

This skill runs in a forked subagent of type `cpv-skills-menu-agent`: that agent is the expert for this task and its own frontmatter pins the model and effort it runs with. The skill text below is its whole task; it does not see the conversation that started it.

Task input: `$ARGUMENTS` (a plugin path, optionally with `--check`).

## Prerequisites

- A Claude Code plugin with `.claude-plugin/plugin.json`.
- Write access to the plugin tree (not needed with `--check`).
- `uv` on `$PATH`.

## Instructions

1. Resolve the plugin root from `$ARGUMENTS`; with none, use the current directory. Stop and report if `.claude-plugin/plugin.json` is missing.
2. Look for the plugin's skills menu: `skills/*the-skills-menu/SKILL.md`.
3. **No menu.** Load `claude-plugins-validation:cpv-the-skills-menu-create` with the plugin root and follow it. It creates the menu and the roster in one pass. Then go to step 7.
4. **Menu present.** Check the roster:
   `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/cpv_agent_roster.py" --plugin "<plugin root>" --check`
   Exit 0 means the roster is in step: report it and stop. With `--check` in `$ARGUMENTS`, report the findings and stop here without writing.
5. **Drift.** Run the same command with `--write`. It adds a row for each new agent, fixes Model, Effort and Spawn cells from the frontmatter, drops rows of agents that no longer exist, and keeps every Stage, Use cases and Not for cell you already wrote.
6. For each row left at stage `unclassified`, read that agent file and fill Stage, Use cases and Not for. A renamed agent shows as one dropped and one added row: carry the old row's prose over. Run `--check` again; it must exit 0.
7. Report in three lines: verdict, rows added or fixed or dropped, and the menu path.

## Output

The plugin's skills menu with a roster in step with its `agents/` folder, and a three-line report. Nothing outside the menu skill is changed by this skill.

## Error Handling

| # | Error | Resolution |
|---|-------|------------|
| 1 | No `.claude-plugin/plugin.json` | Stop; say which path was checked |
| 2 | Plugin has no `agents/` folder or no agent files | Not an error: report 0 agents, write nothing |
| 3 | An agent has no `model:` or `effort:` | The row shows `inherit` / `default`; tell the caller which agent, do not invent a value |
| 4 | An agent file has no frontmatter | The script skips it; report it as needing repair by `cpv-plugin-fixer-agent` |
| 5 | The menu has the old plain `## Agents` table | `--write` replaces it with the roster section |
| 6 | `--check` still fails after `--write` | A prose cell is a placeholder; fill it, then check again |
| 7 | A pin looks wrong for the agent's job | Do not change it here; report it and point at `/cpv-evaluate-agent-variants`, which measures instead of judging |

## Examples

```text
/cpv-add-expert-agents-to-skill-menu ~/code/my-plugin
/cpv-add-expert-agents-to-skill-menu ~/code/my-plugin --check
```

```yaml
Skill({skill: "claude-plugins-validation:cpv-add-expert-agents-to-skill-menu", args: "~/code/my-plugin"})
```

## Resources

- `${CLAUDE_PLUGIN_ROOT}/scripts/cpv_agent_roster.py` — `--check` and `--write`, the deterministic half
- `skills/cpv-the-skills-menu-create/references/the-skills-menu-spec.md` — section "Expert agent roster" (shape, who writes which column, how the pins are chosen)
- `cpv-the-skills-menu-create` — creates the menu and the roster together
