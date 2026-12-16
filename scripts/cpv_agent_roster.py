#!/usr/bin/env python3
"""Keep a plugin's skills menu in step with the expert agents the plugin ships.

Why this exists (owner order 2026-12-16, card YRNHO0K2): every main agent must be
able to read, in the plugin's skills menu, which expert agents exist, what each
one is for, its exact ``subagent_type`` and the model and effort to run it with.
The model and effort columns are NOT prose: they are copied from the agent's own
frontmatter, so the menu can never promise a model the agent does not pin.

The roster is one table between two HTML comment markers in ``references/expert-agents.md`` of the
menu skill (a SKILL.md body is limited to about 5000 tokens, so the menu's ``SKILL.md`` keeps only a
short section that links to it). This script owns the deterministic columns (agent, model, effort,
spawn) and migrates an older roster that sat inside ``SKILL.md``. The prose columns (stage, use cases,
not for) belong to the expert agent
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
# The roster table lives in a reference file of the menu skill (a skill body is limited to about 5000
# tokens); the menu's SKILL.md keeps a short section that links to it and embeds its heading list.
REF_NAME = "expert-agents.md"
REF_TOC = "Expert agents by stage · How to spawn an expert · Roster"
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


def _ref_path(menu: Path) -> Path:
    return menu.parent / "references" / REF_NAME


def _roster_home(menu: Path) -> Path | None:
    """The file that holds the roster block: the reference file next to the menu, else the menu itself
    (the older layout, which `sync` migrates)."""
    for candidate in (_ref_path(menu), menu):
        if candidate.is_file() and START in candidate.read_text(encoding="utf-8"):
            return candidate
    return None


def _reference_text(table: str) -> str:
    # The Table of Contents section is what the validator requires of every reference file (progressive
    # discovery); a file written without it fails the plugin's own strict scan.
    return (
        "# Expert agents by stage\n\n## Table of Contents\n\n"
        "- [How to spawn an expert](#how-to-spawn-an-expert)\n- [Roster](#roster)\n\n"
        "## How to spawn an expert\n\n" + INTRO + "\n\n## Roster\n\n"
        + START + "\n" + table + "\n" + END + "\n"
    )


def _menu_stub() -> str:
    return (
        f"{SECTION_TITLE}\n\n"
        "Every expert agent of this plugin, by stage, with its use cases, what it is not for, the exact "
        "`subagent_type` to spawn it with and the model and effort pinned in its own frontmatter, is in the "
        "linked roster. Read it before you dispatch any agent.\n\n"
        f"- [expert-agents](references/{REF_NAME}) — the roster table and how to spawn an expert.\n"
        f"  > {REF_TOC}\n"
    )


def _with_stub(menu_text: str) -> str:
    """The menu text with the roster section replaced by the short stub (or the stub added)."""
    stub = _menu_stub()
    title = re.search(rf"^{re.escape(SECTION_TITLE)}[^\n]*\n", menu_text, re.MULTILINE)
    old = title or _OLD_AGENTS_SECTION.search(menu_text)
    if old:  # replace the whole section: the stub supersedes it (also the old plain "## Agents" table)
        nxt = re.compile(r"^## ", re.MULTILINE).search(menu_text, old.end())
        return menu_text[: old.start()] + stub + "\n" + (menu_text[nxt.start() :] if nxt else "")
    anchor = _ANCHOR_HEADINGS.search(menu_text)
    if anchor:
        return menu_text[: anchor.start()] + stub + "\n" + menu_text[anchor.start() :]
    return menu_text.rstrip("\n") + "\n\n" + stub


def check(root: Path) -> list[str]:
    """Every way the roster differs from the agents' frontmatter. Empty list means in step."""
    menu = find_menu(root)
    if menu is None:
        return ["no skills menu found (skills/*the-skills-menu/SKILL.md)"]
    home = _roster_home(menu)
    if home is None:
        return [f"{menu.relative_to(root)}: no roster block between {START} and {END}"]
    parsed = parse_block(home.read_text(encoding="utf-8"))
    if parsed is None:
        return [f"{home.relative_to(root)}: no roster block between {START} and {END}"]
    rows, _order = parsed
    plugin = plugin_name(root)
    problems: list[str] = []
    if home != menu and f"references/{REF_NAME}" not in menu.read_text(encoding="utf-8"):
        problems.append(f"{menu.relative_to(root)} does not link references/{REF_NAME}")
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


def sync(root: Path, dry_run: bool = False) -> tuple[Path | None, list[str]]:
    """Create or update the roster. Returns (menu path or None, human-readable changes).

    The table lives in ``references/expert-agents.md`` next to the menu; the menu's SKILL.md holds a
    short linking section. A roster found inside SKILL.md (the older layout) is moved out. Never
    deletes a prose cell: an existing row keeps its stage, use cases and not-for. A row whose agent
    no longer exists is dropped and reported, so a rename cannot leave a dead name in the menu.
    """
    menu = find_menu(root)
    if menu is None:
        return None, ["no skills menu: create it with the cpv-the-skills-menu-create skill first"]
    agents = load_agents(root)
    if not agents:
        return menu, []
    plugin = plugin_name(root)
    home = _roster_home(menu)
    old_text = home.read_text(encoding="utf-8") if home else ""
    parsed = parse_block(old_text) if home else None
    prose = {n: r for n, (r, _c) in parsed[0].items()} if parsed else {}
    order = parsed[1] if parsed else []
    table = render_table(plugin, agents, prose, order)
    changes = [f"added {a.name}" for a in agents if a.name not in prose]
    changes += [f"dropped {n} (no such agent)" for n in prose if n not in {a.name for a in agents}]
    ref = _ref_path(menu)
    menu_text = menu.read_text(encoding="utf-8")
    new_menu = menu_text
    if home == ref:
        start, end = old_text.find(START), old_text.find(END)
        new_ref = old_text[: start + len(START)] + "\n" + table + "\n" + old_text[end:]
        if f"references/{REF_NAME}" not in menu_text:
            new_menu = _with_stub(menu_text)
            changes.insert(0, "linked the roster reference from the menu")
    else:
        new_ref = _reference_text(table)
        new_menu = _with_stub(menu_text)
        changes.insert(
            0,
            f"created references/{REF_NAME}" if home is None else f"moved the roster out of SKILL.md into references/{REF_NAME}",
        )
    ref_text = ref.read_text(encoding="utf-8") if ref.is_file() else ""
    if new_ref != ref_text or new_menu != menu_text:
        if not changes:
            changes.append("refreshed model, effort or spawn cells")
        if not dry_run:
            ref.parent.mkdir(parents=True, exist_ok=True)
            ref.write_text(new_ref, encoding="utf-8")
            if new_menu != menu_text:
                menu.write_text(new_menu, encoding="utf-8")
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
