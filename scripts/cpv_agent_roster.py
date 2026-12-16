#!/usr/bin/env python3
"""Keep a plugin's skills menu in step with the expert agents the plugin ships.

Why this exists (owner order 2026-12-16, card YRNHO0K2): every main agent must be
able to read, in the plugin's skills menu, which expert agents exist, what each
one is for, its exact ``subagent_type`` and the model and effort to run it with.
The model and effort columns are NOT prose: they are copied from the agent's own
frontmatter, so the menu can never promise a model the agent does not pin.

The roster is one table between two HTML comment markers inside the menu's
``SKILL.md``. This script owns the deterministic columns (agent, model, effort,
spawn). The prose columns (stage, use cases, not for) belong to the expert agent
``cpv-skills-menu-agent``: this script only preserves them, and gives a new agent
the stage ``unclassified`` so it can never pass for finished.

Usage:
    cpv_agent_roster.py --plugin <plugin root> --check    # exit 1 on any drift
    cpv_agent_roster.py --plugin <plugin root> --write    # add, fix, report
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

START = "<!-- cpv-agents-start -->"
END = "<!-- cpv-agents-end -->"
SECTION_TITLE = "## Expert agents by stage"
UNCLASSIFIED = "unclassified"
NOT_FOR_DEFAULT = "—"
HEADER = "| Stage | Agent | Use cases | Not for | Model | Effort | Spawn with (exact `subagent_type`) |"
DIVIDER = "|---|---|---|---|---|---|---|"
INTRO = (
    "Any main agent can spawn every agent below with the Agent tool: set `subagent_type` to the exact "
    "string in the last column. Spawning by name applies the model and effort pinned in the agent's own "
    "frontmatter (the Model and Effort columns). They are the minimum judged enough to do that agent's "
    "job without errors, read from its work, not measured live; run `/cpv-evaluate-agent-variants` to "
    "measure them. Pass a `model` override only to escalate after a failure, never to save cost on a "
    "harder job. Choose by Stage and Use cases, and read Not for before you spawn."
)
# Where a new roster section goes when the menu has no roster and no "## Agents" section.
_ANCHOR_HEADINGS = re.compile(r"^## (Invocation|Output|Error|Examples|Resources)\b", re.MULTILINE)
_OLD_AGENTS_SECTION = re.compile(r"^## Agents\b[^\n]*\n", re.MULTILINE)
_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
_FIRST_SENTENCE = re.compile(r"^(.+?[.!?])(?:\s|$)", re.DOTALL)


@dataclass(frozen=True)
class AgentInfo:
    name: str
    description: str
    model: str  # "inherit" when the agent pins none
    effort: str  # "default" when the agent pins none


@dataclass
class Row:
    stage: str
    use: str
    not_for: str


def _clean(value: object) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def plugin_name(root: Path) -> str:
    manifest = root / ".claude-plugin" / "plugin.json"
    try:
        return str(json.loads(manifest.read_text(encoding="utf-8"))["name"])
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(f"cpv_agent_roster: cannot read plugin name from {manifest}: {exc}") from exc


def load_agents(root: Path) -> list[AgentInfo]:
    from cpv_validation_common import parse_frontmatter

    agents: list[AgentInfo] = []
    agents_dir = root / "agents"
    if not agents_dir.is_dir():
        return agents
    for md in sorted(agents_dir.glob("*.md")):
        fm, _body, _end = parse_frontmatter(md.read_text(encoding="utf-8"))
        if not isinstance(fm, dict):
            continue  # not an agent file (no frontmatter); the agent validator reports it
        model = _clean(fm.get("model") or "inherit")
        effort = _clean(fm.get("effort") or "default")
        agents.append(AgentInfo(_clean(fm.get("name") or md.stem), _clean(fm.get("description") or ""), model, effort))
    return agents


def find_menu(root: Path) -> Path | None:
    """The plugin's own skills menu: ``skills/<prefix>-the-skills-menu/SKILL.md`` (never the -create skill)."""
    skills = root / "skills"
    if not skills.is_dir():
        return None
    for skill_dir in sorted(skills.iterdir()):
        if skill_dir.name.endswith("the-skills-menu") and (skill_dir / "SKILL.md").is_file():
            return skill_dir / "SKILL.md"
    return None


def spawn_cell(plugin: str, agent: AgentInfo) -> str:
    return f'`Agent(subagent_type="{plugin}:{agent.name}")`'


def _split_row(line: str) -> list[str]:
    inner = line.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") and not inner.endswith("\\|") else inner
    return [part.strip() for part in _UNESCAPED_PIPE.split(inner)]


def parse_block(text: str) -> tuple[dict[str, tuple[Row, list[str]]], list[str]] | None:
    """Return ({agent name: (prose, full cells)}, row order), or None when the markers are absent."""
    start, end = text.find(START), text.find(END)
    if start < 0 or end < start:
        return None
    rows: dict[str, tuple[Row, list[str]]] = {}
    order: list[str] = []
    for line in text[start + len(START) : end].splitlines():
        if not line.lstrip().startswith("|") or set(line.replace("|", "").strip()) <= {"-", ":", " "}:
            continue
        cells = _split_row(line)
        if len(cells) != 7 or cells[0].lower() == "stage":
            continue
        name = cells[1].strip("`")
        rows[name] = (Row(cells[0], cells[2], cells[3]), cells)
        order.append(name)
    return rows, order


def _default_row(agent: AgentInfo) -> Row:
    match = _FIRST_SENTENCE.match(agent.description)
    return Row(UNCLASSIFIED, _cell(match.group(1) if match else agent.description), NOT_FOR_DEFAULT)


def render_table(plugin: str, agents: list[AgentInfo], prose: dict[str, Row], order: list[str]) -> str:
    by_name = {a.name: a for a in agents}
    names = [n for n in order if n in by_name] + sorted(n for n in by_name if n not in order)
    lines = [HEADER, DIVIDER]
    for name in names:
        agent = by_name[name]
        row = prose.get(name) or _default_row(agent)
        lines.append(
            f"| {row.stage} | `{agent.name}` | {row.use} | {row.not_for} | {agent.model} | {agent.effort} | "
            f"{spawn_cell(plugin, agent)} |"
        )
    return "\n".join(lines)


def check(root: Path) -> list[str]:
    """Every way the roster differs from the agents' frontmatter. Empty list means in step."""
    menu = find_menu(root)
    if menu is None:
        return ["no skills menu found (skills/*the-skills-menu/SKILL.md)"]
    parsed = parse_block(menu.read_text(encoding="utf-8"))
    if parsed is None:
        return [f"{menu.relative_to(root)}: no roster block between {START} and {END}"]
    rows, _order = parsed
    plugin = plugin_name(root)
    problems: list[str] = []
    seen: set[str] = set()
    for agent in load_agents(root):
        seen.add(agent.name)
        if agent.name not in rows:
            problems.append(f"agent {agent.name} has no roster row")
            continue
        row, cells = rows[agent.name]
        if cells[4] != agent.model:
            problems.append(f"{agent.name}: roster model {cells[4]!r} differs from frontmatter {agent.model!r}")
        if cells[5] != agent.effort:
            problems.append(f"{agent.name}: roster effort {cells[5]!r} differs from frontmatter {agent.effort!r}")
        if cells[6] != spawn_cell(plugin, agent):
            problems.append(f"{agent.name}: spawn cell differs from {spawn_cell(plugin, agent)}")
        if row.stage.lower() == UNCLASSIFIED or not row.use or not row.not_for:
            problems.append(f"{agent.name}: stage, use cases or not-for is still a placeholder")
    problems.extend(f"roster row {name} names no agent in agents/" for name in rows if name not in seen)
    return problems


def _section(plugin: str, table: str) -> str:
    return f"{SECTION_TITLE}\n\n{INTRO}\n\n{START}\n{table}\n{END}\n"


def sync(root: Path, dry_run: bool = False) -> tuple[Path | None, list[str]]:
    """Create or update the roster. Returns (menu path or None, human-readable changes).

    Never deletes a prose cell: an existing row keeps its stage, use cases and not-for.
    A row whose agent no longer exists is dropped and reported, so a rename cannot leave a
    dead name in the menu.
    """
    menu = find_menu(root)
    if menu is None:
        return None, ["no skills menu: create it with the cpv-the-skills-menu-create skill first"]
    text = menu.read_text(encoding="utf-8")
    agents = load_agents(root)
    if not agents:
        return menu, []
    plugin = plugin_name(root)
    parsed = parse_block(text)
    prose = {n: r for n, (r, _c) in parsed[0].items()} if parsed else {}
    order = parsed[1] if parsed else []
    table = render_table(plugin, agents, prose, order)
    changes = [f"added {a.name}" for a in agents if a.name not in prose]
    changes += [f"dropped {n} (no such agent)" for n in prose if n not in {a.name for a in agents}]
    if parsed:
        start, end = text.find(START), text.find(END)
        new_text = text[: start + len(START)] + "\n" + table + "\n" + text[end:]
    else:
        section = _section(plugin, table)
        old = _OLD_AGENTS_SECTION.search(text)
        anchor = _ANCHOR_HEADINGS.search(text)
        if old:  # replace the old plain "## Agents" table: the roster supersedes it
            nxt = re.compile(r"^## ", re.MULTILINE).search(text, old.end())
            new_text = text[: old.start()] + section + "\n" + (text[nxt.start() :] if nxt else "")
        elif anchor:
            new_text = text[: anchor.start()] + section + "\n" + text[anchor.start() :]
        else:
            new_text = text.rstrip("\n") + "\n\n" + section
        changes.insert(0, "created the roster section")
    if new_text != text:
        if not changes:
            changes.append("refreshed model, effort or spawn cells")
        if not dry_run:
            menu.write_text(new_text, encoding="utf-8")
    return menu, changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plugin", required=True, type=Path, help="absolute path of the plugin root")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="report drift, exit 1 when any")
    mode.add_argument("--write", action="store_true", help="create or update the roster")
    parser.add_argument("--dry-run", action="store_true", help="with --write: report without writing")
    args = parser.parse_args()
    root = args.plugin.resolve()
    if args.check:
        problems = check(root)
        for problem in problems:
            print(f"ROSTER: {problem}")
        print(f"roster: {'in step' if not problems else str(len(problems)) + ' problem(s)'}")
        return 1 if problems else 0
    menu, changes = sync(root, args.dry_run)
    for change in changes:
        print(f"ROSTER: {change}")
    if menu is None:
        return 1
    leftover = [p for p in check(root) if "placeholder" in p] if not args.dry_run else []
    for item in leftover:
        print(f"ROSTER: needs prose from cpv-skills-menu-agent: {item}")
    print("roster: written" if changes and not args.dry_run else "roster: nothing to write")
    return 0


if __name__ == "__main__":
    sys.exit(main())
