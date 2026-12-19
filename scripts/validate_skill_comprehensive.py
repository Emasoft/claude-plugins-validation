#!/usr/bin/env python3
"""
Claude Plugins Validation - Comprehensive Skill Validator

Validates individual skill directories using 210+ validation techniques from:
- AgentSkills OpenSpec (skills-ref library) - 44 rules + i18n, NFKC normalization
- Nixtla Quality Standards (strict mode) - Required sections, description quality
- Meta-Skill Validation - 8+1 Pillars, token budgets, checklists
- Component Validators - Multi-scale scoring (0-3), letter grading (A-F)
- Official Anthropic Documentation - XML tags, vague names, gerund naming,
  reference file TOC, nesting depth, Windows path detection, MCP tool format,
  time-sensitive info detection, metadata validation, scripts shebang check
- Claude Code skills.md - String substitutions, dynamic context, model field,
  argument-hint, hooks field validation
- Best Practices - Checklist patterns, examples patterns, workflow steps,
  feedback loops, package dependency detection

Usage:
    uv run python scripts/validate_skill_comprehensive.py path/to/skill/
    uv run python scripts/validate_skill_comprehensive.py path/to/skill/ --verbose
    uv run python scripts/validate_skill_comprehensive.py path/to/skill/ --json
    uv run python scripts/validate_skill_comprehensive.py path/to/skill/ --strict  # Nixtla strict mode
    uv run python scripts/validate_skill_comprehensive.py path/to/skill/ --pillars # 8+1 Pillars validation

Exit codes (derived purely from the highest-severity issue, NOT from the
letter grade — the A-F grade is an independent score-based axis and does not
map 1:1 to the exit code):
    0 - No CRITICAL/MAJOR/MINOR issues (the letter grade may still be A-F
        depending on the overall quality score)
    1 - At least one CRITICAL issue
    2 - At least one MAJOR issue (and no CRITICAL)
    3 - At least one MINOR issue (and no CRITICAL/MAJOR)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cpv_token_estimate import estimate_tokens
from cpv_validation_common import (
    BUILTIN_AGENT_TYPES,
    COLORS,
    DESCRIPTION_TOKEN_LIMIT,
    EXIT_CRITICAL,
    EXIT_MAJOR,
    EXIT_MINOR,
    EXIT_OK,
    MIN_DESCRIPTION_CHARS,
    SKILL_BODY_TOKEN_LIMIT,
    SKILL_FRONTMATTER_FIELDS,
    VALID_CONTEXT_VALUES,
    VALID_EFFORT_VALUES,
    VALID_HOOK_EVENTS,
    VALID_PLUGIN_ENV_VARS,
    VALID_TOOLS,
    WHEN_TO_USE_TOKEN_LIMIT,
    Level,
    check_token_limit,
    has_numbered_prose_steps,
    is_accepted_frontmatter_bool,
    is_known_skill_frontmatter_key,
    is_valid_model,
    is_valid_plugin_env_var,
    load_cpv_config,
    removed_cpv_size_keys_present,
    save_report_and_print_summary,
    validate_component_name,
    validate_toc_embedding,
    warn_fork_background_default,
)
from cpv_validation_common import (
    ValidationReport as BaseValidationReport,
)
from cpv_validation_common import (
    ValidationResult as BaseValidationResult,
)
from cpv_validation_common import (
    parse_frontmatter as _shared_parse_frontmatter,
)

# =============================================================================
# Constants from Multiple Validation Sources
# =============================================================================

# Level type imported from cpv_validation_common

# --- AgentSkills OpenSpec Constants ---
# Skill ``description`` / ``when_to_use`` size is now token-based (TRDD-021250b5)
# via DESCRIPTION_TOKEN_LIMIT / WHEN_TO_USE_TOKEN_LIMIT from cpv_validation_common.
# The old char-based caps (MAX_DESCRIPTION_COMBINED_LENGTH / the readability
# MAX_DESCRIPTION_WARN heuristic / the MAX_DESCRIPTION_LENGTH alias) were removed:
# characters are a poor proxy for what Claude Code actually truncates, and the
# token gate is non-negotiable (no per-plugin override).
MAX_COMPATIBILITY_LENGTH = 500

# AgentSkills OpenSpec allowed fields (strict whitelist)
OPENSPEC_ALLOWED_FIELDS = {
    "name",
    "description",
    "license",
    "allowed-tools",
    "metadata",
    "compatibility",
}

# --- Claude Code Extended Fields ---
CLAUDE_CODE_FIELDS = SKILL_FRONTMATTER_FIELDS

# --- Nixtla/Enterprise Extended Fields ---
ENTERPRISE_REQUIRED_FIELDS = {"name", "description", "allowed-tools", "version", "author", "license"}
ENTERPRISE_OPTIONAL_FIELDS = {"model", "disable-model-invocation", "mode", "tags", "metadata"}
# NOTE: previously included ``when_to_use``, but per Claude Code docs
# (skills.md in v2.1.98+) this is an officially supported supplemental
# trigger-guidance field that concatenates with ``description`` up to a
# 1,536-char combined cap. Flagging it as deprecated produced a false
# positive MINOR on every skill that used it. Empty set for now; add
# real deprecations here as they appear in future releases.
DEPRECATED_FIELDS: set[str] = set()

# Combine all known fields (includes OpenSpec, Claude Code, and Enterprise fields)
ALL_KNOWN_FIELDS = (
    OPENSPEC_ALLOWED_FIELDS | CLAUDE_CODE_FIELDS | ENTERPRISE_REQUIRED_FIELDS | ENTERPRISE_OPTIONAL_FIELDS
)

# --- Token Budget Constants ---
# Body / description / when_to_use size is token-based (TRDD-021250b5) — the
# char/word caps (MAX_CHAR_COUNT_*, MAX_WORD_COUNT_*, MAX_DESCRIPTION_WARN) were
# removed in favour of SKILL_BODY_TOKEN_LIMIT / DESCRIPTION_TOKEN_LIMIT /
# WHEN_TO_USE_TOKEN_LIMIT (single source of truth in cpv_validation_common).
# MAX_SKILL_LINES stays as a structural progressive-disclosure guard.
MAX_SKILL_LINES = 500  # Hard limit — MAJOR if exceeded
MAX_FRONTMATTER_CHARS_WARN = 12000
MAX_FRONTMATTER_CHARS_ERROR = 15000

# --- Valid Values ---
# VALID_CONTEXT_VALUES and BUILTIN_AGENT_TYPES imported from cpv_validation_common
# Model validity is delegated to the shared is_valid_model (single source of
# truth) — the local set + regex were removed (audit CRITICAL C1 / MAJOR M1).

# VALID_TOOLS imported from cpv_validation_common

# --- Nixtla Strict Mode Required Sections ---
REQUIRED_SECTIONS = [
    "## Overview",
    "## Prerequisites",
    "## Instructions",
    "## Output",
    "## Error Handling",
    "## Examples",
    "## Resources",
]

# --- Description Quality Patterns (Nixtla Strict Mode) ---
RE_DESCRIPTION_USE_WHEN = re.compile(r"[Uu]se\s+when\s+", re.IGNORECASE)
RE_DESCRIPTION_TRIGGER_WITH = re.compile(r"[Tt]rigger\s+with\s+", re.IGNORECASE)
# Agent-facing alternatives for non-user-invocable skills.
# The third pattern (RE_USED_VIA) is the v2.93.0 universal-skills-index
# phrasing per TRDD-478d9687 — agents discover skills via the catalog rather
# than via per-agent preload lists.
RE_LOADED_BY = re.compile(r"[Ll]oaded\s+by\s+", re.IGNORECASE)
RE_USED_BY = re.compile(r"[Uu]sed\s+by\s+", re.IGNORECASE)
RE_USED_VIA_THE_SKILLS_MENU = re.compile(
    r"(?:[Uu]sed|[Ll]oaded)\s+(?:dynamically\s+)?(?:by\s+\S+\s+)?via\s+(?:cpv-the-skills-menu|skills-index)",
    re.IGNORECASE,
)
RE_FIRST_PERSON = re.compile(r"\b(I\s+can|I\s+will|I\s+am|I\s+help)\b", re.IGNORECASE)
RE_SECOND_PERSON = re.compile(r"\b(You\s+can|You\s+should|You\s+will|You\s+need)\b", re.IGNORECASE)

# --- Path Validation Patterns ---
ABSOLUTE_PATH_PATTERNS = [
    (re.compile(r"/home/\w+/"), "/home/..."),
    (re.compile(r"/Users/\w+/"), "/Users/..."),
    # Raw string `r"...\\..."` is ONE literal backslash in the regex, which in
    # turn matches a single `\` character — i.e. a real Windows path segment
    # like `C:\Users\alice\`. The previous `r"...\\\\..."` required a literal
    # DOUBLE backslash (`C:\\Users\\`) and so silently missed every genuine
    # Windows path. Do NOT "fix" this by adding more backslashes.
    (re.compile(r"[A-Za-z]:\\Users\\"), "C:\\Users\\..."),
]

# --- Reference Pattern ---
RE_BASEDIR_SCRIPTS = re.compile(r"\{baseDir\}/scripts/([^\s\}]+)")
RE_BASEDIR_REFERENCES = re.compile(r"\{baseDir\}/references/([^\s\}]+)")
RE_BASEDIR_ASSETS = re.compile(r"\{baseDir\}/assets/([^\s\}]+)")

# --- XML Tag Pattern (Anthropic docs forbid XML tags in name/description) ---
# Issue #36 (closes): the original ``r"<[a-zA-Z][^>]*>"`` over-matched
# every angle-bracket placeholder convention people use in
# documentation prose: ``<sha>``, ``<placeholder>``, ``<N>``,
# ``<https://example.com>`` (autolink-style markdown), etc. None of
# these are XML tags — they are typed placeholder names.
#
# A real XML/HTML tag in skill-description text would always come in
# a balanced pair (``<tag>...</tag>``) or as a self-closing form
# (``<tag/>``, ``<tag attr=...//>``). The pattern below detects exactly
# those two shapes by requiring EITHER:
#   * an opening tag followed (anywhere in the string) by its matching
#     closing tag — ``<TAG[ attrs...]>...</TAG>`` (case-insensitive
#     backref), OR
#   * a self-closing tag — ``<TAG[ attrs...]/>``.
# Single ``<word>`` placeholders no longer match — only structural
# tags do.
RE_XML_TAG = re.compile(
    r"<([a-zA-Z][a-zA-Z0-9:_.-]*)\b[^>]*>.*?</\1>"  # balanced pair
    r"|<[a-zA-Z][a-zA-Z0-9:_.-]*\b[^>]*/>",  # self-closing
    re.DOTALL,
)

# --- Vague/Generic Name Words (Anthropic docs recommend against these) ---
VAGUE_NAME_WORDS = {
    "helper",
    "helpers",
    "util",
    "utils",
    "utility",
    "utilities",
    "tool",
    "tools",
    "document",
    "documents",
    "data",
    "file",
    "files",
    "misc",
    "general",
    "common",
    "shared",
    "base",
    "core",
}

# --- Gerund Pattern (verb + -ing, recommended by Anthropic docs) ---
# Anthropic recommends the gerund (verb + -ing) as the FIRST segment of the
# name, e.g. 'processing-pdfs', 'analyzing-data', 'building-apis' — exactly
# the examples this validator suggests. The previous pattern required the
# '-ing' token in the SECOND segment, so it matched 'pdf-processing' (gerund
# last) but rejected 'processing-pdfs' (gerund first), inverting the intent.
# (audit MEDIUM #56)
RE_GERUND_NAME = re.compile(r"^[a-z]*ing(-[a-z]+)+$")

# --- Reference File TOC ---
# TOC must appear in the first 200 characters of referenced .md files

# --- Windows Backslash Pattern (any backslash in path context) ---
RE_WINDOWS_PATH = re.compile(r"\\[a-zA-Z_]")

# --- MCP Tool Reference Pattern (Anthropic docs: must use ServerName:tool_name format) ---
# Detects unqualified MCP tool references like "use the read_file tool" instead of "serena:read_file"
RE_MCP_TOOL_UNQUALIFIED = re.compile(
    r"\b(use|call|invoke|run)\s+(the\s+)?([a-z_]+_[a-z_]+)\s+(tool|function)\b",
    re.IGNORECASE,
)

# --- Time-Sensitive Information Pattern (Anthropic docs: avoid dates/versions that will go stale) ---
RE_TIME_SENSITIVE = re.compile(
    r"\b(before|after|until|starting|ending|since|as of)\s+"
    r"(January|February|March|April|May|June|July|August|September|October|November|December|\d{4}|v?\d+\.\d+)",
    re.IGNORECASE,
)

# --- String Substitution Patterns (skills.md: $ARGUMENTS, $ARGUMENTS[N], $N, ${CLAUDE_SESSION_ID}) ---
RE_ARGUMENTS_VAR = re.compile(r"\$ARGUMENTS(?!\[)")  # $ARGUMENTS (not followed by [)
RE_ARGUMENTS_INDEX = re.compile(r"\$ARGUMENTS\[(\d+)\]")  # $ARGUMENTS[N]
RE_SHORTHAND_ARG = re.compile(r"\$(\d+)(?!\d)")  # $N shorthand (e.g., $1, $2)
RE_SESSION_ID_VAR = re.compile(r"\$\{CLAUDE_SESSION_ID\}")
RE_SKILL_DIR_VAR = re.compile(r"\$\{CLAUDE_SKILL_DIR\}")
# Valid ${} substitution variables in skills are resolved via
# cpv_validation_common.is_valid_plugin_env_var (handles both the fixed
# VALID_PLUGIN_ENV_VARS set and the dynamic CLAUDE_PLUGIN_OPTION_<KEY> and
# user_config.<KEY> patterns — GAP-57).
#
# The character class intentionally includes lowercase letters and `.` so the
# ``${user_config.KEY}`` dotted token (plugins-reference.md L433) is captured.
# The captured inner name is then dispatched to ``is_valid_plugin_env_var``
# which applies the full pattern set.
RE_BRACED_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.]*)\}")  # Matches ${ANY_VAR} or ${user_config.KEY}

# --- Dynamic Context Injection Pattern (skills.md: !`command`) ---
# The bang MUST be immediately adjacent to the opening backtick. A space
# between them (`! `command``) is NOT valid dynamic-context syntax — Claude
# Code only executes the command when it reads `!` directly followed by the
# backtick. A `\s*` here wrongly accepted the space variant as correct and
# let it pass silently; without it the space variant is correctly caught as
# broken by RE_BANG_ONE_BACKTICK instead. (audit MEDIUM #57)
RE_DYNAMIC_CONTEXT = re.compile(r"!`[^`]+`")  # Correct: !`command` (no space before backtick)

# Broken dynamic context pattern — exactly one backtick (the "no backticks at
# all" case is covered inline by the shell_command_words scan in
# validate_dynamic_context, so a separate RE_BANG_NO_BACKTICKS regex was dead
# code and was removed — audit MINOR m2).
# Matches "!`command" (missing closing backtick) or "!command`" (missing opening backtick)
RE_BANG_ONE_BACKTICK = re.compile(r"!`[^`\n]+$|!(?!`)[^`\n]+`", re.MULTILINE)

# --- Ultrathink Keyword (skills.md: enables extended thinking) ---
RE_ULTRATHINK = re.compile(r"\bultrathink\b", re.IGNORECASE)

# --- Checklist Pattern (best practices: [ ] and [x] checkboxes) ---
# Match both unordered (- [ ]) and numbered (1. [ ]) checklist formats
RE_CHECKLIST = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\[[x ]\]", re.IGNORECASE | re.MULTILINE)

# --- Examples Pattern (best practices: input/output examples) ---
RE_EXAMPLE_BLOCK = re.compile(r"```.*?\n.*?```", re.DOTALL)  # Code blocks
RE_INPUT_OUTPUT = re.compile(r"\b(input|output|example|result)[:：]\s*", re.IGNORECASE)

# --- Workflow Steps Pattern (best practices: numbered workflow steps) ---
RE_WORKFLOW_STEPS = re.compile(r"(?m)^\s*(\d+)\.\s+\S+")

# --- Feedback Loop Pattern (best practices: validate → fix → repeat) ---
RE_FEEDBACK_LOOP = re.compile(
    r"\b(validate|verify|check|test)\s*[→\->]+\s*(fix|correct|update|adjust)",
    re.IGNORECASE,
)

# --- Package Dependency Pattern (best practices: pip install, npm install, etc.) ---
RE_PACKAGE_INSTALL = re.compile(
    r"\b(pip\s+install|npm\s+install|yarn\s+add|cargo\s+add|go\s+get|brew\s+install)\s+\S+",
    re.IGNORECASE,
)

# --- Checklist Copy Pattern (best practices lines 410, 452: complex workflows need copyable checklists) ---
# Exact phrases from Anthropic docs:
#   "Copy this checklist and track your progress:"
#   "Copy this checklist and check off items as you complete them:"
RE_CHECKLIST_COPY_PHRASE = re.compile(
    r"copy\s+this\s+checklist\s+and\s+(track\s+your\s+progress|check\s+off\s+items)",
    re.IGNORECASE,
)

# --- Template Pattern (best practices lines 585-634: output templates) ---
RE_TEMPLATE_STRICT = re.compile(
    r"(ALWAYS\s+use\s+this\s+(exact\s+)?template|use\s+this\s+exact\s+template)",
    re.IGNORECASE,
)
RE_TEMPLATE_FLEXIBLE = re.compile(
    r"(sensible\s+default\s+format|use\s+your\s+(best\s+)?judgment|adjust\s+as\s+needed)",
    re.IGNORECASE,
)

# --- 8+1 Pillars for lang-* and convert-* skills ---
EIGHT_PILLARS = [
    ("Module", ["import", "export", "module", "use", "require", "package", "namespace"]),
    ("Error", ["Result", "Exception", "Error", "try", "catch", "?", "unwrap", "panic"]),
    ("Concurrency", ["async", "await", "thread", "channel", "spawn", "Actor", "mutex", "lock"]),
    ("Metaprogramming", ["macro", "decorator", "@", "derive", "annotation", "quote", "defmacro"]),
    ("Zero/Default", ["null", "None", "nil", "Option", "Maybe", "default", "?", "undefined"]),
    ("Serialization", ["JSON", "serde", "marshal", "encode", "decode", "parse", "serialize"]),
    ("Build", ["Cargo", "npm", "pip", "mix", "make", "package.json", "deps", "go mod"]),
    ("Testing", ["test", "describe", "it", "assert", "expect", "mock", "#[test]", "pytest"]),
]

NINTH_PILLAR = ("Dev Workflow/REPL", ["REPL", "iex", "ghci", "clj", "hot reload", "interactive"])

# Languages requiring 9th pillar
REPL_CENTRIC_LANGUAGES = {"clojure", "elixir", "erlang", "haskell", "fsharp", "f#", "lisp", "scheme", "racket"}

# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class ComprehensiveValidationResult(BaseValidationResult):
    """Validation result for the comprehensive skill validator.

    Identical to the canonical ValidationResult (level, message, file, line,
    phase, fixable, fix_id, category, suggestion); `category` is inherited from
    the base class (default ""). The former per-result ``score`` field was dead
    data — written but never read, and never serialised by to_dict(); the grade
    is derived purely from level counts in calculate_overall_score(). Removed
    along with the unused ``Score`` Literal type. (audit NIT n7)
    """


@dataclass
class PillarScore:
    """Score for a single pillar (0.0, 0.5, or 1.0)."""

    name: str
    score: float  # 0.0 = missing, 0.5 = partial, 1.0 = full
    notes: str = ""


@dataclass
class ComprehensiveSkillReport(BaseValidationReport):
    """Extended validation report with comprehensive skill scoring.

    Extends the canonical ValidationReport (which has results, fixable_issues,
    valid_items, failed_items, and all base convenience methods) with skill-specific
    fields: skill_path, pillar_scores, category_scores, overall_score, grade.
    """

    skill_path: str = ""
    pillar_scores: list[PillarScore] = field(default_factory=list)
    category_scores: dict[str, float] = field(default_factory=dict)
    overall_score: float = 0.0
    grade: str = "F"

    def add(
        self,
        level: Level,
        message: str,
        file: str | None = None,
        line: int | None = None,
        phase: str | None = None,
        fixable: bool = False,
        fix_id: str | None = None,
        *,
        category: str | None = None,
        suggestion: str | None = None,
    ) -> None:
        """Add a validation result with an optional category tag.

        ``suggestion`` is accepted (and forwarded) so this override stays
        Liskov-compatible with the widened base ``ValidationReport.add``
        (audit m9). The comprehensive validator does not set it itself, but the
        signature must match the base so a base-typed caller can pass it.
        """
        result = ComprehensiveValidationResult(
            level=level,
            message=message,
            file=file,
            line=line,
            phase=phase,
            fixable=fixable,
            fix_id=fix_id,
            category=category or "",
            suggestion=suggestion,
        )
        self.results.append(result)

    def passed(self, message: str, file: str | None = None, category: str | None = None) -> None:
        """Add a passed check with optional category."""
        self.add("PASSED", message, file, category=category)

    def info(self, message: str, file: str | None = None, line: int | None = None, category: str | None = None) -> None:
        """Add an info message with optional category.

        ``line`` is accepted for Liskov compatibility with the parent
        ValidationReport.info() (added so demote-to-info paths can call
        ``getattr(report, level)(msg, file, line)`` uniformly). The
        per-skill comprehensive scorer doesn't track line for INFO, so
        the value is forwarded to ``self.add`` and stored on the result
        for any consumer that wants it.
        """
        self.add("INFO", message, file, line, category=category)

    def nit(self, message: str, file: str | None = None, line: int | None = None, category: str | None = None) -> None:
        """Add a NIT issue (category-tagged override of ValidationReport.nit).

        NOTE: this comprehensive validator's main() returns plain
        ``report.exit_code`` and its ``--strict`` flag means *Nixtla strict
        mode*, NOT the NIT-blocking strict of ``exit_code_strict()``. So a NIT
        emitted here never blocks the run. The override exists for Liskov
        compatibility (the base ``nit`` doesn't accept ``category``); it is kept
        for parity even though no current code path calls it. (audit NIT n6)
        """
        self.add("NIT", message, file, line, category=category)

    def warning(
        self, message: str, file: str | None = None, line: int | None = None, category: str | None = None
    ) -> None:
        """Add a warning -- never blocks validation, always reported."""
        self.add("WARNING", message, file, line, category=category)

    def minor(
        self, message: str, file: str | None = None, line: int | None = None, category: str | None = None
    ) -> None:
        """Add a minor issue with optional category."""
        self.add("MINOR", message, file, line, category=category)

    def major(
        self, message: str, file: str | None = None, line: int | None = None, category: str | None = None
    ) -> None:
        """Add a major issue with optional category."""
        self.add("MAJOR", message, file, line, category=category)

    def critical(
        self, message: str, file: str | None = None, line: int | None = None, category: str | None = None
    ) -> None:
        """Add a critical issue with optional category."""
        self.add("CRITICAL", message, file, line, category=category)

    @property
    def exit_code(self) -> int:
        """Get appropriate exit code based on highest severity issue.

        Uses the canonical exit code constants from cpv_validation_common.
        """
        if self.has_critical:
            return EXIT_CRITICAL
        if self.has_major:
            return EXIT_MAJOR
        if self.has_minor:
            return EXIT_MINOR
        return EXIT_OK

    def calculate_grade(self) -> None:
        """Calculate letter grade based on overall score.

        Uses simplified A/B/C/D/F scale for comprehensive skill reports,
        matching the original grading thresholds used by this validator.
        """
        if self.overall_score >= 90:
            self.grade = "A"
        elif self.overall_score >= 80:
            self.grade = "B"
        elif self.overall_score >= 70:
            self.grade = "C"
        elif self.overall_score >= 60:
            self.grade = "D"
        else:
            self.grade = "F"


# Backward compatibility aliases for tests and internal usage
ValidationResult = ComprehensiveValidationResult
ValidationReport = ComprehensiveSkillReport


# =============================================================================
# Parsing Functions
# =============================================================================


def parse_frontmatter(content: str) -> tuple[dict[str, Any] | None, str, int]:
    """Parse YAML frontmatter from skill content.

    Thin wrapper over the shared ``cpv_validation_common.parse_frontmatter``
    (single source of truth — BOM strip + delimiter-LINE closer, audit m5/m6).
    Uses the shared default pyyaml backend, matching the previous inline
    ``yaml.safe_load`` behavior exactly. The returned ``frontmatter_end_line``
    feeds the M2 body-line offsets.

    Returns ``(frontmatter_dict, body_content, frontmatter_end_line)`` and
    ``(None, content, 0)`` when no frontmatter is found.
    """
    return _shared_parse_frontmatter(content)


def find_skill_md(skill_dir: Path) -> Path | None:
    """Find the SKILL.md file (uppercase preferred, lowercase accepted)."""
    for name in ("SKILL.md", "skill.md"):
        path = skill_dir / name
        if path.exists():
            return path
    return None


# GAP-53: plugins-reference.md L465 allows `"skills": ["./"]` (or `"."`) to
# declare that the plugin ROOT is itself the skill. This is ambiguous because:
#   (a) CPV must NOT traverse into `skills/` — the root IS the skill;
#   (b) SKILL.md must live at the plugin root (not in ./skills/SKILL.md);
#   (c) the skill's invocation name comes from the SKILL.md frontmatter
#       `name` field, falling back to the plugin directory basename.
# Callers (validate_plugin.py) should invoke this helper and, if true, emit
# a MINOR warning that the self-reference is ambiguous AND validate the
# plugin root as the skill directly (not under ./skills/).
_SKILLS_SELF_POINTING_VALUES = frozenset({"./", "."})


def is_self_pointing_skill_path(path: str) -> bool:
    """Return True if a declared `skills: [...]` entry points to the plugin root.

    Per plugins-reference.md L465, `"skills": ["./"]` (or ``"."``) means
    "the plugin root itself is a skill — look for SKILL.md at the root".
    CPV emits MINOR for this case because it is a legitimate-but-ambiguous
    self-reference that confuses skill discovery; when seen, the caller must
    validate the plugin root as the skill directory directly (not traverse
    into ``./skills/``).

    Accepts leading/trailing whitespace (stripped).
    """
    if not isinstance(path, str):
        return False
    return path.strip() in _SKILLS_SELF_POINTING_VALUES


# =============================================================================
# Validation Functions
# =============================================================================


def validate_skill_md_exists(skill_path: Path, report: ValidationReport) -> bool:
    """Validate SKILL.md exists (required)."""
    skill_md = find_skill_md(skill_path)

    if skill_md is None:
        report.critical("SKILL.md not found (required)", "SKILL.md", category="Structure")
        return False

    if skill_md.name == "skill.md":
        report.minor("SKILL.md should be uppercase (found 'skill.md')", "skill.md", category="Structure")
    else:
        report.passed("SKILL.md exists", "SKILL.md", category="Structure")
    return True


def validate_frontmatter_structure(content: str, report: ValidationReport) -> dict[str, Any] | None:
    """Validate YAML frontmatter structure."""
    # Strip a leading UTF-8 BOM so the `startswith("---")` + `_fm_lines[0]`
    # checks below agree with parse_frontmatter (which strips it too). Without
    # this a BOM-prefixed file would be mislabelled "No YAML frontmatter found".
    # (audit MINOR m6)
    content = content.lstrip("﻿")
    if not content.startswith("---"):
        report.info("No YAML frontmatter found (optional but recommended)", "SKILL.md", category="Frontmatter")
        return None

    frontmatter, _, _ = parse_frontmatter(content)

    if frontmatter is None and content.startswith("---"):
        report.critical(
            "Malformed YAML frontmatter (missing closing --- or invalid YAML)",
            "SKILL.md",
            category="Frontmatter",
        )
        return None

    if frontmatter is None:
        return None

    # Check frontmatter size (token budget). Extract the text BETWEEN the
    # opening and closing `---` delimiter LINES — not a bare `---` substring,
    # which would mis-measure a value that itself contains `---` (consistent
    # with parse_frontmatter above).
    _fm_lines = content.split("\n")
    _fm_close = next((k for k in range(1, len(_fm_lines)) if _fm_lines[k].strip() == "---"), None)
    fm_str = (
        "\n".join(_fm_lines[1:_fm_close])
        if (_fm_lines and _fm_lines[0].strip() == "---" and _fm_close is not None)
        else ""
    )
    fm_chars = len(fm_str)
    if fm_chars > MAX_FRONTMATTER_CHARS_ERROR:
        report.critical(
            f"Frontmatter exceeds {MAX_FRONTMATTER_CHARS_ERROR} characters ({fm_chars} chars)",
            "SKILL.md",
            category="Token Budget",
        )
    elif fm_chars > MAX_FRONTMATTER_CHARS_WARN:
        report.minor(
            f"Frontmatter exceeds {MAX_FRONTMATTER_CHARS_WARN} characters ({fm_chars} chars)",
            "SKILL.md",
            category="Token Budget",
        )

    report.passed("Valid YAML frontmatter", "SKILL.md", category="Frontmatter")
    return frontmatter


def validate_name_field(
    frontmatter: dict[str, Any],
    skill_dir_name: str,
    report: ValidationReport,
    strict_openspec: bool = False,
    skip_dir_name_check: bool = False,
    body: str = "",
) -> None:
    """Validate the 'name' frontmatter field with AgentSkills OpenSpec rules.

    ``skip_dir_name_check`` suppresses the frontmatter-name vs directory-name
    match. Set it for a root-level SKILL.md (CC v2.1.142): such a skill has no
    ``skills/<name>/`` directory — its directory IS the plugin root, whose name
    (often a version string under the plugin cache) is unrelated to the skill
    name, so the match would be a guaranteed false positive.
    """
    if "name" not in frontmatter:
        if strict_openspec:
            report.critical("Missing required field: 'name'", "SKILL.md", category="Frontmatter")
        else:
            report.info(
                f"No 'name' field (will use directory name: {skill_dir_name})",
                "SKILL.md",
                category="Frontmatter",
            )
        name = skill_dir_name
    else:
        name = frontmatter["name"]
        report.passed(f"'name' field present: {name}", "SKILL.md", category="Frontmatter")

    if not isinstance(name, str):
        report.critical(f"'name' must be a string, got {type(name).__name__}", "SKILL.md", category="Frontmatter")
        return

    # Unicode NFKC normalization (AgentSkills OpenSpec)
    name = unicodedata.normalize("NFKC", name.strip())

    # Uniform naming validation via shared function (length, pattern, end-digit, dir-name match)
    # Dir-name match is always MAJOR when name is in frontmatter
    validate_component_name(
        name,
        "skill",
        report,
        directory_name=(
            unicodedata.normalize("NFKC", skill_dir_name) if "name" in frontmatter and not skip_dir_name_check else None
        ),
    )

    # Reserved words check (Anthropic-specific)
    name_lower = name.lower()
    if "anthropic" in name_lower or "claude" in name_lower:
        report.major(f"Skill name contains reserved word: {name}", "SKILL.md", category="Frontmatter")

    # XML tag check (Anthropic docs)
    if RE_XML_TAG.search(name):
        report.critical(
            f"Skill name contains XML tags (forbidden): {name}",
            "SKILL.md",
            category="Frontmatter",
        )

    # Vague/generic name check (Anthropic docs)
    name_parts = set(name.split("-"))
    vague_matches = name_parts & VAGUE_NAME_WORDS
    # Issue 268 item 2: in a skill whose body mentions the mod tool API, `tool` names the subject.
    if re.search(r"\$\.tool\.|\btool\.register\b|\bregisterTool\b", body):
        vague_matches -= {"tool", "tools"}
    if vague_matches:
        report.minor(
            f"Skill name uses vague/generic word(s): {', '.join(sorted(vague_matches))} - "
            "consider more specific naming (e.g., 'processing-pdfs' instead of 'pdf-helper')",
            "SKILL.md",
            category="Frontmatter",
        )

    # Gerund naming recommendation (Anthropic docs: verb + -ing format preferred)
    if not RE_GERUND_NAME.match(name):
        # Only suggest if name has a reasonable structure already
        if "-" in name and len(name) > 5:
            report.info(
                f"Consider gerund naming pattern (verb + -ing) for skill: {name} "
                "(e.g., 'processing-pdfs', 'analyzing-data', 'building-apis')",
                "SKILL.md",
                category="Frontmatter",
            )


def validate_description_field(
    frontmatter: dict[str, Any],
    body: str,
    report: ValidationReport,
    strict_mode: bool = False,
) -> None:
    """Validate the 'description' field with Nixtla quality standards."""
    if "description" not in frontmatter:
        if body.strip():
            report.info(
                "No 'description' field (will use first paragraph of content)",
                "SKILL.md",
                category="Frontmatter",
            )
        else:
            report.major(
                "No 'description' field and no body content for fallback",
                "SKILL.md",
                category="Frontmatter",
            )
        return

    desc = frontmatter["description"]
    if not isinstance(desc, str):
        report.major(
            f"'description' must be a string, got {type(desc).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    # XML tag check (Anthropic docs forbid XML tags in description)
    if RE_XML_TAG.search(desc):
        report.major(
            "Description contains XML tags (forbidden) - use plain text",
            "SKILL.md",
            category="Description Quality",
        )

    # Length checks. Threshold aligned to 10 chars to match validate_skill.py
    # and validate_command.py — the three validators previously disagreed
    # (10 / 10 / 20) on what "very short" means for the same field. The ideal
    # single source of truth is a shared MIN_DESCRIPTION_CHARS constant in
    # cpv_validation_common (follow-up). (audit MINOR m4)
    if len(desc) < MIN_DESCRIPTION_CHARS:
        report.minor(
            f"Description is very short (< {MIN_DESCRIPTION_CHARS} chars)", "SKILL.md", category="Description Quality"
        )

    # Size is token-based (TRDD-021250b5), not char-based — characters are a poor
    # proxy for what Claude Code actually truncates in the skill listing.
    # ``description`` and ``when_to_use`` are gated independently against the
    # shared token limits (single source of truth in cpv_validation_common).
    check_token_limit(
        desc,
        DESCRIPTION_TOKEN_LIMIT,
        report,
        "SKILL.md",
        "'description'",
        "Tighten to a focused sentence — move trigger detail into the skill body.",
    )
    wtu = frontmatter.get("when_to_use") or ""
    if isinstance(wtu, str):
        check_token_limit(
            wtu,
            WHEN_TO_USE_TOKEN_LIMIT,
            report,
            "SKILL.md",
            "'when_to_use'",
            "Tighten it.",
        )

    # Determine if this skill is user-invocable (default True per spec)
    is_user_invocable = frontmatter.get("user-invocable", True)

    # Nixtla strict mode quality checks
    if strict_mode:
        if is_user_invocable:
            # User-facing skill: requires "Use when..." and "Trigger with..."
            # 'Use when ...' is the hard requirement (MAJOR); 'Trigger with ...'
            # is a strong recommendation (MINOR). Earlier the MINOR message
            # claimed both were "required", contradicting its own severity —
            # a MINOR finding cannot describe a hard requirement. Each message
            # now states the requirement level that matches how it is emitted.
            # (audit LOW #137)
            if not RE_DESCRIPTION_USE_WHEN.search(desc):
                report.major(
                    "Description must include 'Use when ...' phrase (Nixtla strict mode). "
                    "'Use when ...' is required; 'Trigger with ...' is recommended.",
                    "SKILL.md",
                    category="Description Quality",
                )
            if not RE_DESCRIPTION_TRIGGER_WITH.search(desc):
                report.minor(
                    "Description should include 'Trigger with ...' phrase (Nixtla strict mode) "
                    "in addition to 'Use when ...' for better discoverability.",
                    "SKILL.md",
                    category="Description Quality",
                )
        else:
            # Agent-only skill: requires "Use when..." and "Loaded by..." or "Used by..."
            if not RE_DESCRIPTION_USE_WHEN.search(desc):
                report.major(
                    "Description must include 'Use when ...' phrase so agents know when to consult this skill.",
                    "SKILL.md",
                    category="Description Quality",
                )
            if (
                not RE_LOADED_BY.search(desc)
                and not RE_USED_BY.search(desc)
                and not RE_USED_VIA_THE_SKILLS_MENU.search(desc)
            ):
                report.minor(
                    "Non-user-invocable skill should include 'Loaded by <agent-name>', "
                    "'Used by <agent-name>', or the v2.94.0 universal-catalog phrasing "
                    "'Used (dynamically) via cpv-the-skills-menu' / 'Loaded via cpv-the-skills-menu' "
                    "(TRDD-478d9687 / cpv-the-skills-menu method) so it's clear how agents "
                    "discover this skill.",
                    "SKILL.md",
                    category="Description Quality",
                )

        # No first person
        if RE_FIRST_PERSON.search(desc):
            report.major(
                "Description must NOT use first person (I can / I will)",
                "SKILL.md",
                category="Description Quality",
            )

        # No second person
        if RE_SECOND_PERSON.search(desc):
            report.major(
                "Description must NOT use second person (You can / You should)",
                "SKILL.md",
                category="Description Quality",
            )
    else:
        # Non-strict mode - just warn
        if not RE_DESCRIPTION_USE_WHEN.search(desc):
            report.info(
                "Description should include 'Use when ...' phrase for better discoverability",
                "SKILL.md",
                category="Description Quality",
            )

    report.passed("'description' field present", "SKILL.md", category="Frontmatter")


def _split_tools_string(tools: str) -> list[str]:
    """Split a tools string into individual tool names, respecting parenthesized scopes.

    Handles both comma-delimited (Nixtla) and space-delimited (OpenSpec) formats,
    without breaking scoped tools like Bash(git:*,gh:*,python:*).
    """
    # If no commas at all, space-delimited
    if "," not in tools:
        return tools.split()
    # If no parentheses, simple comma split
    if "(" not in tools:
        return [t.strip() for t in tools.split(",")]
    # Comma-delimited with parenthesized groups — split only on commas outside parens
    result: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in tools:
        if ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            token = "".join(current).strip()
            if token:
                result.append(token)
            current = []
        else:
            current.append(ch)
    token = "".join(current).strip()
    if token:
        result.append(token)
    # If parentheses are unbalanced, the paren-aware split above silently
    # merges tokens (unbalanced `(` keeps depth>0 forever, so subsequent
    # commas never split). Fall back to a naive comma split so malformed
    # input still produces the expected token count; downstream callers then
    # flag the individual unknown tool(s). This prevents a single typo like
    # "Bash(git:*, Read" from being reported as one mystery token.
    if depth != 0:
        return [t.strip() for t in tools.split(",") if t.strip()]
    return result


def validate_allowed_tools_field(
    frontmatter: dict[str, Any],
    report: ValidationReport,
    strict_mode: bool = False,
    strict_openspec: bool = False,
) -> None:
    """Validate the 'allowed-tools' field with Nixtla strict mode and OpenSpec support.

    OpenSpec uses space-delimited format: "Bash(jq:*) Bash(git:*)"
    Nixtla uses comma-separated format: "Read, Write, Edit"
    """
    if "allowed-tools" not in frontmatter:
        return

    tools = frontmatter["allowed-tools"]

    # Nixtla strict mode: must be CSV string, not YAML array
    if isinstance(tools, list):
        if strict_mode:
            report.major(
                "'allowed-tools' must be comma-separated string (CSV), not YAML array",
                "SKILL.md",
                category="Frontmatter",
            )
        tool_list = tools
    elif isinstance(tools, str):
        # OpenSpec uses space-delimited format for scoped tools like "Bash(jq:*) Bash(git:*)"
        # Nixtla uses comma-delimited format like "Read, Write, Edit"
        # Both formats may contain scoped tools with commas inside parens: Bash(git:*,gh:*)
        # Use parenthesis-aware splitting to avoid breaking scoped tool groups
        tool_list = _split_tools_string(tools)
        if strict_openspec and "(" in tools and ")" in tools and "," not in tools:
            report.passed(
                "'allowed-tools' uses OpenSpec space-delimited format",
                "SKILL.md",
                category="Frontmatter",
            )
    else:
        report.major(
            f"'allowed-tools' must be string or list, got {type(tools).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    if not tool_list:
        # An empty allowed-tools ([] or "") is a VALID, explicit declaration that
        # the skill is permitted NO tools (chat-only) — distinct from an ABSENT
        # field, which means "inherit all tools" (handled by the early return at
        # the top of this function). It never blocks (WARNING), but it IS
        # surfaced because an empty array is most often a mistaken attempt at
        # "allow everything" — for which the correct syntax is to omit the field.
        report.warning(
            "'allowed-tools' is empty ([]) — this forbids ALL tools, only "
            "chatting is allowed. If this is not intentional, fix it. If it was "
            "a mistaken attempt at allowing all tools, omitting the "
            "'allowed-tools' field entirely is the correct syntax (an absent "
            "field means all tools allowed).",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    # Validate individual tools
    for tool in tool_list:
        # Guard against YAML list items that aren't strings (e.g. int, bool, None).
        # Before this guard, `tool.split("(")` would raise AttributeError and crash
        # the whole run for a single malformed entry like `- 42` in an allowed-tools
        # YAML list. Report it as MAJOR and skip — we cannot classify a non-string
        # as a tool name.
        if not isinstance(tool, str):
            report.major(
                f"'allowed-tools' list item must be string, got {type(tool).__name__}: {tool!r}",
                "SKILL.md",
                category="Frontmatter",
            )
            continue
        # Handle scoped tools like Bash(git:*)
        base_tool = tool.split("(")[0].strip()
        if base_tool and base_tool not in VALID_TOOLS and not base_tool.startswith("mcp__"):
            report.info(
                f"Unknown tool '{base_tool}' (may be valid if custom MCP tool)",
                "SKILL.md",
                category="Frontmatter",
            )
        # Warnings for renamed / removed tools, kept in VALID_TOOLS so they get
        # these targeted messages instead of a generic "unknown tool" finding.
        # Same wording + WARNING severity as validate_agent (keep in lock-step):
        # CC v2.1.277 removed TaskOutput, but tools-reference still says
        # "Deprecated", so a blocking tier would over-reach.
        if base_tool == "TaskOutput":
            report.warning(
                "Tool 'TaskOutput' was removed in Claude Code v2.1.277 — listing it grants nothing; "
                "read the task's output file with Read",
                "SKILL.md",
                category="Frontmatter",
            )
        elif base_tool == "Task":
            report.warning(
                "Tool 'Task' was renamed to 'Agent' in v2.1.63; 'Task' still works as an alias",
                "SKILL.md",
                category="Frontmatter",
            )
        elif base_tool in ("TodoRead", "Notebook", "MultiEdit"):
            report.warning(
                f"Tool '{base_tool}' is not in the current tools-reference spec. Verify existence before shipping.",
                "SKILL.md",
                category="Frontmatter",
            )

    # Nixtla strict mode: forbid unscoped Bash and Monitor.
    # Monitor uses the same permission semantics as Bash (it runs a background
    # command and feeds output lines to Claude), so the same restriction applies.
    if strict_mode:
        for unscoped_tool in ("Bash", "Monitor"):
            if unscoped_tool in tool_list:
                report.major(
                    f"Unscoped '{unscoped_tool}' forbidden in strict mode - "
                    f"use scoped {unscoped_tool}(git:*) or {unscoped_tool}(npm:*)",
                    "SKILL.md",
                    category="Frontmatter",
                )

    # Over-permissioning advisory — not blocking (v2.26.0 — smarter count).
    #
    # Previous behaviour (pre-v2.26.0) emitted this WARNING any time the raw
    # tool_list length exceeded 10. That counted `Bash(git:*)`, `Bash(gh:*)`,
    # `Bash(uv:*)` as three separate tools, which meant legitimate skills
    # binding to multiple Bash sub-scopes tripped the advisory even with a
    # tight total permission surface.
    #
    # Three changes here, each independently reducing false positives:
    # 1. **Collapse `Bash(...)` sub-patterns to 1.** All scoped Bash
    #    entries count as a single tool — they are sub-scopes of the same
    #    underlying Bash permission, not independent capabilities. Same
    #    treatment for `Monitor(...)`, which has the same semantics.
    # 2. **Raise the threshold from 10 to 15.** With collapsed Bash counts,
    #    15 is a comfortable budget for skills that legitimately need a
    #    broad surface (review-and-fix skills, orchestrators).
    # 3. **Exempt non-user-invocable skills.** A skill declared
    #    `user-invocable: false` runs only when an agent loads it — the
    #    agent's own tool allowlist already gates usage. The skill's
    #    declared tools describe what it *might* use, not a direct user
    #    permission grant, so the least-privilege pressure belongs on the
    #    agent, not the skill.
    effective_tool_count = _count_distinct_tool_surfaces(tool_list)
    is_non_invocable = frontmatter.get("user-invocable") is False
    if effective_tool_count > 15 and not is_non_invocable:
        report.warning(
            f"Many tools permitted ({effective_tool_count} distinct tool "
            f"surfaces; raw list has {len(tool_list)} entries). Consider "
            f"limiting — fewer tools means a smaller attack surface and "
            f"clearer skill intent. If the broad surface is intentional "
            f"(e.g. a review-and-fix skill that needs Read/Write/Edit + "
            f"Agent + MCPs), declaring `user-invocable: false` on the "
            f"skill suppresses this advisory since agent-loaded skills "
            f"inherit gating from the agent's own allowlist.",
            "SKILL.md",
            category="Frontmatter",
        )

    report.passed(f"'allowed-tools' field valid: {len(tool_list)} tool(s)", "SKILL.md", category="Frontmatter")


def _count_distinct_tool_surfaces(tool_list: list[Any]) -> int:
    """Return the count of distinct tool *surfaces* in ``tool_list``.

    Scoped tools like ``Bash(git:*)`` and ``Bash(gh:*)`` belong to the same
    underlying surface (the shell) and count as one. Same for
    ``Monitor(...)``. All other tools count individually. Non-string
    entries are ignored (they are already flagged as MAJOR upstream).
    """
    collapsible = {"Bash", "Monitor"}
    distinct: set[str] = set()
    for tool in tool_list:
        if not isinstance(tool, str):
            continue
        base = tool.split("(")[0].strip()
        if not base:
            continue
        if base in collapsible:
            distinct.add(base)
        else:
            distinct.add(tool.strip())
    return len(distinct)


def validate_metadata_field(
    frontmatter: dict[str, Any],
    report: ValidationReport,
) -> None:
    """Validate the 'metadata' field (must be string key-value pairs per OpenSpec)."""
    if "metadata" not in frontmatter:
        return

    metadata = frontmatter["metadata"]

    if not isinstance(metadata, dict):
        report.major(
            f"'metadata' must be a key-value mapping (dict), got {type(metadata).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    # Known top-level fields that should NOT be under metadata:
    # If found here, warn about misplacement instead of type-mismatch
    top_level_fields = SKILL_FRONTMATTER_FIELDS | OPENSPEC_ALLOWED_FIELDS | ENTERPRISE_OPTIONAL_FIELDS

    # Validate all values are strings (OpenSpec requirement)
    for key, value in metadata.items():
        if not isinstance(key, str):
            report.major(
                f"'metadata' key must be string, got {type(key).__name__}: {key}",
                "SKILL.md",
                category="Frontmatter",
            )
            continue

        # Detect known frontmatter fields misplaced under metadata:
        if key in top_level_fields and key != "metadata":
            report.warning(
                f"'{key}' is a standard frontmatter field but is nested under 'metadata:'. "
                f"Move it to the top level of the frontmatter for correct validation.",
                "SKILL.md",
                category="Frontmatter",
            )
            # Skip the generic string type check — the field has its own type rules at top level
            continue

        if not isinstance(value, str):
            report.minor(
                f"'metadata.{key}' value should be string for OpenSpec compliance, got {type(value).__name__}",
                "SKILL.md",
                category="Frontmatter",
            )

    report.passed(f"'metadata' field valid: {len(metadata)} entries", "SKILL.md", category="Frontmatter")


def validate_compatibility_field(
    frontmatter: dict[str, Any],
    report: ValidationReport,
) -> None:
    """Validate the 'compatibility' field (OpenSpec: string, max 500 chars)."""
    if "compatibility" not in frontmatter:
        return

    compatibility = frontmatter["compatibility"]

    if not isinstance(compatibility, str):
        report.major(
            f"'compatibility' must be a string, got {type(compatibility).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    if len(compatibility) > MAX_COMPATIBILITY_LENGTH:
        report.major(
            f"'compatibility' exceeds {MAX_COMPATIBILITY_LENGTH} characters ({len(compatibility)} chars)",
            "SKILL.md",
            category="Frontmatter",
        )
    else:
        report.passed(f"'compatibility' field valid ({len(compatibility)} chars)", "SKILL.md", category="Frontmatter")


def validate_license_field(
    frontmatter: dict[str, Any],
    report: ValidationReport,
) -> None:
    """Validate the 'license' field (OpenSpec: string type)."""
    if "license" not in frontmatter:
        return

    license_val = frontmatter["license"]

    if not isinstance(license_val, str):
        report.major(
            f"'license' must be a string, got {type(license_val).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    if not license_val.strip():
        report.minor("'license' field is empty", "SKILL.md", category="Frontmatter")
    else:
        report.passed(f"'license' field valid: {license_val}", "SKILL.md", category="Frontmatter")


def validate_argument_hint_field(
    frontmatter: dict[str, Any],
    report: ValidationReport,
) -> None:
    """Validate the 'argument-hint' field (skills.md: string, shown during autocomplete)."""
    if "argument-hint" not in frontmatter:
        return

    hint = frontmatter["argument-hint"]

    if not isinstance(hint, str):
        report.major(
            f"'argument-hint' must be a string, got {type(hint).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    if not hint.strip():
        report.minor("'argument-hint' field is empty", "SKILL.md", category="Frontmatter")
    else:
        report.passed("'argument-hint' field valid", "SKILL.md", category="Frontmatter")


def validate_model_field(
    frontmatter: dict[str, Any],
    report: ValidationReport,
) -> None:
    """Validate the 'model' field (skills.md: sonnet, opus, haiku, or inherit).

    Note: haiku receives a minor penalty as it is considered less reliable
    — UNLESS the skill also declares ``context: fork``, in which case the
    haiku override is the explicit reason the skill exists (the fork
    spawns a fresh subagent with no inherited history, so haiku actually
    takes effect without silently degrading against an opus-scale parent
    context). Context-fork skills are intentional, bounded, single-turn
    helpers — exactly the workload haiku is designed for.
    """
    if "model" not in frontmatter:
        return

    model = frontmatter["model"]

    if not isinstance(model, str):
        report.major(
            f"'model' must be a string, got {type(model).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    # Validity gate routes through the SHARED is_valid_model (single source of
    # truth) — the same gate validate_command + validate_skill use. The old
    # local VALID_MODEL_VALUES set + regex rejected documented, in-use aliases
    # (`opus[1m]`, `default`, `opusplan`, `sonnet[1m]`, `claude-opus-4-6[1m]`),
    # emitting a FALSE blocking MAJOR — CPV contradicting its own model gate.
    # (audit CRITICAL C1 / MAJOR M1)
    if not is_valid_model(model):
        report.major(
            f"Invalid 'model' value: '{model}'. Valid: sonnet, opus, haiku, fable, "
            "inherit, default, opusplan (optionally with [1m]), or full ID like claude-opus-5",
            "SKILL.md",
            category="Frontmatter",
        )
    elif model.lower() in {"haiku", "haiku[1m]"} or model.lower().startswith("claude-haiku"):
        # Haiku penalty: haiku is less reliable for complex skills. Applied
        # AFTER the validity gate, covering the short alias (`haiku`/`haiku[1m]`)
        # and full `claude-haiku-*` IDs.
        # Exemption: context-fork skills opt into haiku INTENTIONALLY — that's
        # the whole reason context: fork exists (fresh subagent, no inherited
        # opus-scale context, so haiku actually takes effect). Skipping the
        # penalty is correct because the policy ("haiku is risky") does not
        # apply to a bounded single-turn fork.
        if frontmatter.get("context") == "fork":
            report.passed(
                f"'model' field valid: {model} (context: fork — intentional bounded haiku render)",
                "SKILL.md",
                category="Frontmatter",
            )
        else:
            report.minor(
                "'model: haiku' specified - haiku is less reliable for complex tasks. "
                "Consider using 'sonnet' or 'inherit' for better accuracy.",
                "SKILL.md",
                category="Frontmatter",
            )
    else:
        report.passed(f"'model' field valid: {model}", "SKILL.md", category="Frontmatter")


def validate_hooks_field(
    frontmatter: dict[str, Any],
    report: ValidationReport,
) -> None:
    """Validate the 'hooks' field (skills.md: must be valid hook structure)."""
    if "hooks" not in frontmatter:
        return

    hooks = frontmatter["hooks"]

    # Hooks can be a string (path to hooks.json) or a dict (inline hooks)
    if isinstance(hooks, str):
        if not hooks.strip():
            report.minor("'hooks' field is empty string", "SKILL.md", category="Frontmatter")
        else:
            report.passed(f"'hooks' field references: {hooks}", "SKILL.md", category="Frontmatter")
        return

    if not isinstance(hooks, dict):
        report.major(
            f"'hooks' must be a string (path) or dict (inline config), got {type(hooks).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    # Validate hook structure (keys should be valid hook event names)
    valid_hook_events = VALID_HOOK_EVENTS

    for event_name in hooks.keys():
        if event_name not in valid_hook_events:
            report.minor(
                f"Unknown hook event '{event_name}'. Valid events: PreToolUse, PostToolUse, Stop, etc.",
                "SKILL.md",
                category="Frontmatter",
            )

    report.passed(f"'hooks' field valid: {len(hooks)} event(s) configured", "SKILL.md", category="Frontmatter")


def validate_context_field(frontmatter: dict[str, Any], report: ValidationReport) -> None:
    """Validate the 'context' frontmatter field."""
    if "context" not in frontmatter:
        return

    context = frontmatter["context"]

    if not isinstance(context, str):
        report.critical(
            f"'context' must be a string, got {type(context).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    if context not in VALID_CONTEXT_VALUES:
        report.critical(
            f"Invalid 'context' value: '{context}'. Valid values: {VALID_CONTEXT_VALUES}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    report.passed(f"'context' field valid: {context}", "SKILL.md", category="Frontmatter")
    warn_fork_background_default(frontmatter, report, "SKILL.md")


def validate_agent_field(frontmatter: dict[str, Any], report: ValidationReport) -> None:
    """Validate the 'agent' frontmatter field."""
    if "agent" not in frontmatter:
        if frontmatter.get("context") == "fork":
            report.info(
                "'agent' not specified with context: fork (defaults to general-purpose)",
                "SKILL.md",
                category="Frontmatter",
            )
        return

    agent = frontmatter["agent"]

    if not isinstance(agent, str):
        report.critical(
            f"'agent' must be a string, got {type(agent).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    if frontmatter.get("context") != "fork":
        report.major(
            "'agent' field has no effect without 'context: fork'",
            "SKILL.md",
            category="Frontmatter",
        )

    if agent in BUILTIN_AGENT_TYPES:
        report.passed(f"'agent' field valid (built-in): {agent}", "SKILL.md", category="Frontmatter")
    else:
        report.info(
            f"'agent' value '{agent}' is not a built-in type (may be custom from .claude/agents/)",
            "SKILL.md",
            category="Frontmatter",
        )


def validate_boolean_field(
    frontmatter: dict[str, Any],
    field_name: str,
    report: ValidationReport,
) -> None:
    """Validate a boolean frontmatter field."""
    if field_name not in frontmatter:
        return

    value = frontmatter[field_name]

    if not is_accepted_frontmatter_bool(value):
        report.critical(
            f"'{field_name}' must be a boolean (true/false/yes/no/on/off/1/0), got {type(value).__name__}",
            "SKILL.md",
            category="Frontmatter",
        )
        return

    report.passed(f"'{field_name}' field valid: {value}", "SKILL.md", category="Frontmatter")


def validate_effort_field(frontmatter: dict[str, Any], report: ValidationReport) -> None:
    """Validate the 'effort' frontmatter field (v2.1.80+).

    Accepted values per skills.md L192 + cli-reference.md --effort:
      low | medium | high | xhigh | max

    - ``xhigh`` was added in v2.1.111 for Opus 4.7 only — any non-Opus model
      with ``xhigh`` fails at runtime, so we mirror the same strict check
      applied to ``max``.
    - ``max`` remains supported (Opus 4.6 legacy) for backward compatibility.
    """
    if "effort" not in frontmatter:
        return

    effort_val = frontmatter["effort"]
    if not isinstance(effort_val, str):
        report.major(f"'effort' must be a string, got {type(effort_val).__name__}", "SKILL.md", category="Frontmatter")
        return
    if not effort_val.strip():
        report.major("'effort' field cannot be empty", "SKILL.md", category="Frontmatter")
        return

    if effort_val.lower() not in VALID_EFFORT_VALUES:
        report.major(
            f"Invalid 'effort' value: '{effort_val}'. Must be one of: {sorted(VALID_EFFORT_VALUES)}",
            "SKILL.md",
            category="Frontmatter",
        )
    else:
        report.passed(f"'effort' field valid: {effort_val}", "SKILL.md", category="Frontmatter")

    # "max" and "xhigh" effort require an Opus model.
    # "xhigh" is Opus 4.7 only; "max" is Opus 4.6 legacy. Both fail on non-Opus.
    if effort_val.lower() in {"max", "xhigh"}:
        model = frontmatter.get("model", "")
        model_str = str(model).lower() if model else ""
        if model_str and "opus" not in model_str:
            report.major(
                f"effort: {effort_val} requires an Opus model, but model is '{model}'. "
                "Use effort: high for non-Opus models, or set model: opus.",
                "SKILL.md",
                category="Frontmatter",
            )
        elif not model_str:
            report.warning(
                f"effort: {effort_val} only works with Opus models. No 'model' field set — "
                "this skill will fail if the session uses a non-Opus model. "
                "Consider adding 'model: opus' or using effort: high.",
                "SKILL.md",
                category="Frontmatter",
            )


def validate_shell_field(frontmatter: dict[str, Any], report: ValidationReport) -> None:
    """Validate the 'shell' frontmatter field (v2.1.84)."""
    if "shell" not in frontmatter:
        return

    shell_val = frontmatter["shell"]
    if not isinstance(shell_val, str):
        report.major(f"'shell' must be a string, got {type(shell_val).__name__}", "SKILL.md", category="Frontmatter")
        return
    if not shell_val.strip():
        report.major("'shell' field cannot be empty", "SKILL.md", category="Frontmatter")
        return

    valid_shell_values = {"bash", "powershell"}
    if shell_val.lower() not in valid_shell_values:
        report.major(
            f"Invalid 'shell' value: '{shell_val}'. Must be one of: {sorted(valid_shell_values)}",
            "SKILL.md",
            category="Frontmatter",
        )
    else:
        report.passed(f"'shell' field valid: {shell_val}", "SKILL.md", category="Frontmatter")


def validate_paths_field(frontmatter: dict[str, Any], report: ValidationReport) -> None:
    """Validate the 'paths' frontmatter field (v2.1.84)."""
    if "paths" not in frontmatter:
        return

    paths_val = frontmatter["paths"]
    if paths_val is None:
        report.major(
            "'paths' field cannot be null — use a glob string or YAML list", "SKILL.md", category="Frontmatter"
        )
        return
    # Accepts string (comma-separated) or YAML list
    if isinstance(paths_val, str):
        if not paths_val.strip():
            report.major("'paths' field is empty", "SKILL.md", category="Frontmatter")
        else:
            report.passed(f"'paths' field valid (string): {paths_val[:60]}", "SKILL.md", category="Frontmatter")
    elif isinstance(paths_val, list):
        if not paths_val:
            report.major("'paths' field is an empty list", "SKILL.md", category="Frontmatter")
        elif not all(isinstance(p, str) for p in paths_val):
            report.major("'paths' list must contain only strings", "SKILL.md", category="Frontmatter")
        else:
            report.passed(f"'paths' field valid (list of {len(paths_val)} globs)", "SKILL.md", category="Frontmatter")
    else:
        report.major(
            f"'paths' must be a string or list, got {type(paths_val).__name__}", "SKILL.md", category="Frontmatter"
        )


def validate_field_whitelist(
    frontmatter: dict[str, Any],
    report: ValidationReport,
    strict_openspec: bool = False,
) -> None:
    """Validate frontmatter fields against whitelist."""
    allowed_fields = OPENSPEC_ALLOWED_FIELDS if strict_openspec else ALL_KNOWN_FIELDS

    for key in frontmatter.keys():
        if key in DEPRECATED_FIELDS:
            report.minor(
                f"Deprecated field '{key}' (may be ignored by CLI)",
                "SKILL.md",
                category="Frontmatter",
            )
        elif key not in allowed_fields:
            if strict_openspec:
                report.major(
                    f"Unexpected field '{key}' in frontmatter. OpenSpec allows: {sorted(OPENSPEC_ALLOWED_FIELDS)}",
                    "SKILL.md",
                    category="Frontmatter",
                )
            # v2.1.186: snake_case/camelCase of the four casing-tolerant keys
            # (display-name/default-enabled/fallback/metadata) clear here too — the
            # kebab forms already passed via ALL_KNOWN_FIELDS. strict_openspec stays strict.
            elif not is_known_skill_frontmatter_key(key):
                report.warning(
                    f"Unknown frontmatter field '{key}' (may be ignored by CLI)",
                    "SKILL.md",
                    category="Frontmatter",
                )


def validate_token_budget(
    content: str,
    body: str,
    report: ValidationReport,
) -> None:
    """Validate skill size (line count + token-based body budget).

    Size limits are token-based and non-negotiable (TRDD-021250b5): the old
    char/word caps and the per-plugin ``cpv.max_chars`` / ``cpv.max_lines`` /
    ``cpv.skill_size_severity`` overrides were removed. A validator must not be
    configurable into passing a plugin the runtime will silently truncate, so
    findings are always MAJOR. ``MAX_SKILL_LINES`` stays as a structural
    progressive-disclosure guard (line count is layout, not token cost).

    The removed-override deprecation WARNING is emitted ONCE elsewhere (in
    validate_plugin.validate_manifest for whole-plugin runs, in this module's
    main() for standalone runs) — never per-skill here.
    """
    total_lines = content.count("\n") + 1

    # Line count check — structural progressive-disclosure guard.
    if total_lines > MAX_SKILL_LINES:
        report.major(
            f"SKILL.md has {total_lines} lines (max {MAX_SKILL_LINES}). Use progressive "
            "disclosure — move content to reference files, or split into smaller focused skills.",
            "SKILL.md",
        )
    else:
        report.passed(f"SKILL.md line count OK ({total_lines} lines)", "SKILL.md", category="Token Budget")

    # Body token check — the runtime keeps only ~5000 tokens of body after
    # auto-compaction, so anything above that is silently dropped.
    if not check_token_limit(
        body,
        SKILL_BODY_TOKEN_LIMIT,
        report,
        "SKILL.md",
        "SKILL.md body",
        "Split into smaller, more focused skills — move detail to reference files "
        "(the body is kept only to ~5000 tokens after auto-compaction).",
    ):
        report.passed("SKILL.md body within token budget", "SKILL.md", category="Token Budget")

    # NOTE: the cpv.* size-override deprecation WARNING is NOT emitted here.
    # It concerns a PLUGIN-level key (plugin.json), so emitting it per-skill made
    # validate_plugin fire one identical warning per skill (44× on CPV itself).
    # It now fires ONCE: in validate_plugin.validate_manifest for whole-plugin
    # runs, and in this module's main() for standalone single-skill runs
    # (TRDD-021250b5).


def validate_required_sections(body: str, report: ValidationReport, strict_mode: bool = False) -> None:
    """Validate required sections (Nixtla strict mode)."""
    if not strict_mode:
        return

    for section in REQUIRED_SECTIONS:
        # Use regex to match exact section headers at start of line
        # This prevents false positives like "### Research Output Files" matching "## Output"
        section_pattern = rf"(?m)^{re.escape(section)}\s*$"
        if not re.search(section_pattern, body):
            report.major(
                f"Required section missing: '{section}' (Nixtla strict mode)",
                "SKILL.md",
                category="Required Sections",
            )
        else:
            report.passed(f"Required section present: {section}", "SKILL.md", category="Required Sections")

    # Instructions must have numbered list (only if ## Instructions section actually exists)
    # Use regex to match exact section header, not substring like "## Instructions vs System Prompts"
    instructions_match = re.search(r"(?m)^## Instructions\s*$", body)
    if instructions_match:
        instructions_start = instructions_match.start()
        # Find next ## header (any level 2 header)
        next_section = re.search(r"(?m)^## ", body[instructions_match.end() :])
        if next_section:
            instructions_end = instructions_match.end() + next_section.start()
        else:
            instructions_end = len(body)
        instructions = body[instructions_start:instructions_end]

        has_numbered = bool(re.search(r"(?m)^\s*1\.\s+\S+", instructions))
        if not has_numbered:
            report.major(
                "'## Instructions' must include numbered step-by-step list (e.g., '1. First step\\n2. Second step\\n3. Third step'). Bullet lists (- [ ]) don't satisfy this requirement.",
                "SKILL.md",
                category="Required Sections",
            )


def validate_path_formats(
    body: str, report: ValidationReport, skip_platform_checks: list[str] | None = None, line_offset: int = 0
) -> None:
    """Validate path formats (no absolute paths, forward slashes only).

    Args:
        body: The SKILL.md body content (text AFTER the frontmatter)
        report: ValidationReport to add results to
        skip_platform_checks: List of platforms to skip checks for (e.g., ['windows'])
        line_offset: Number of frontmatter lines preceding ``body`` in the real
            file. Body line ``i`` maps to file line ``i + line_offset`` so the
            reported coordinate points at the actual SKILL.md line. (audit MAJOR M2)
    """
    skip_windows = skip_platform_checks is not None and "windows" in skip_platform_checks

    lines = body.split("\n")
    in_code_block = False
    for i, line in enumerate(lines, 1):
        display_line = i + line_offset
        # Track fenced code blocks (``` or ~~~)
        stripped_line = line.strip()
        if stripped_line.startswith("```") or stripped_line.startswith("~~~"):
            in_code_block = not in_code_block
            continue

        # Skip all path checks inside fenced code blocks
        if in_code_block:
            continue

        # Check for absolute paths
        for pattern, desc in ABSOLUTE_PATH_PATTERNS:
            if pattern.search(line):
                report.major(
                    f"Line {display_line}: contains absolute/OS-specific path ({desc}) - use '{{baseDir}}/...'",
                    "SKILL.md",
                    line=display_line,
                    category="Path Format",
                )

        # Skip Windows path checks if requested
        if skip_windows:
            continue

        # Check for backslashes (Windows-style paths - Anthropic docs require forward slashes)
        if "\\scripts\\" in line or "\\references\\" in line:
            report.major(
                f"Line {display_line}: uses backslashes in path - use forward slashes",
                "SKILL.md",
                line=display_line,
                category="Path Format",
            )
        # Generic Windows backslash detection (any backslash followed by letter).
        # The escape-sequence exemption is evaluated PER MATCH, not per line:
        # a single benign escape (e.g. `\n`) earlier on the line must not mask
        # a genuine `\drive`-style backslash path appearing elsewhere on the
        # same line. Previously the heuristic was line-level, so any escape
        # sequence anywhere suppressed the whole line and produced false
        # negatives. (audit LOW #138)
        elif (
            RE_WINDOWS_PATH.search(line)
            and not stripped_line.startswith(("```", "`", "#", "//"))
        ):
            stripped = line.rstrip()
            is_shell_continuation = stripped.endswith(" \\") or stripped.endswith("\t\\")
            # A RE_WINDOWS_PATH match is `\` + one letter/underscore. Treat the
            # match as a benign string escape only when that letter is a known
            # escape character (\n \t \r \b \f \v \0 \a \x.. \u.. \U..).
            escape_chars = set("ntrbfv0axuU")
            path_like_match = any(
                m.group(0)[1] not in escape_chars for m in RE_WINDOWS_PATH.finditer(line)
            )
            if path_like_match and not is_shell_continuation:
                report.minor(
                    f"Line {display_line}: possible Windows-style path (backslash) - use forward slashes for portability",
                    "SKILL.md",
                    line=display_line,
                    category="Path Format",
                )


def validate_mcp_tool_references(body: str, report: ValidationReport, line_offset: int = 0) -> None:
    """Validate MCP tool references use qualified format (Anthropic docs requirement).

    MCP tools should be referenced with ServerName:tool_name format,
    not just tool_name (e.g., "serena:read_file" not "read_file").

    ``line_offset`` maps body-relative line ``i`` to the real SKILL.md line
    ``i + line_offset`` (frontmatter precedes the body). (audit MAJOR M2)
    """
    # Common MCP tool patterns that should be qualified
    mcp_tool_patterns = [
        "read_file",
        "write_file",
        "list_dir",
        "find_file",
        "search_for_pattern",
        "get_symbols_overview",
        "find_symbol",
        "find_referencing_symbols",
        "replace_symbol_body",
        "execute_shell_command",
    ]

    lines = body.split("\n")
    for i, line in enumerate(lines, 1):
        # Check for unqualified MCP tool references
        match = RE_MCP_TOOL_UNQUALIFIED.search(line)
        if match:
            tool_name = match.group(3)
            # Flag only a CURATED known MCP tool, or a strongly MCP-shaped name
            # (>= 2 underscores → >= 3 snake_case segments like
            # `get_symbols_overview`). The old `or "_" in tool_name` clause
            # fired on ANY single-underscore identifier in prose (e.g. "run the
            # `build_step` function"), producing noise. (audit NIT n3)
            if tool_name in mcp_tool_patterns or tool_name.count("_") >= 2:
                display_line = i + line_offset
                # Advisory quality-opinion (heuristic), not Anthropic-invalidity →
                # WARNING, not blocking MINOR. (audit WARNING agent #7)
                report.warning(
                    f"Line {display_line}: MCP tool reference may need qualification "
                    f"(ServerName:tool_name): '{tool_name}'",
                    "SKILL.md",
                    line=display_line,
                    category="MCP Tools",
                )


def validate_time_sensitive_info(body: str, report: ValidationReport, line_offset: int = 0) -> None:
    """Detect time-sensitive information that may become stale (Anthropic docs).

    Skills should avoid dates, version numbers, and temporal references
    that will become outdated over time.

    ``line_offset`` maps body-relative line ``i`` to the real SKILL.md line
    ``i + line_offset`` (frontmatter precedes the body). (audit MAJOR M2)
    """
    lines = body.split("\n")
    time_sensitive_found = []

    # Track fenced code blocks so the WHOLE block is skipped, not just its
    # fence markers. Code legitimately cites versions/dates (e.g. a pinned
    # dependency or a sample log line) and must not be flagged as stale prose.
    # The previous loop only skipped lines that START with a backtick, so
    # version/date references on inner code lines were scanned despite the
    # "Skip code blocks" intent. (audit MEDIUM #55)
    in_code_block = False
    for i, line in enumerate(lines, 1):
        stripped_line = line.strip()
        # Toggle on a fenced-block delimiter (``` or ~~~) and skip the marker.
        if stripped_line.startswith("```") or stripped_line.startswith("~~~"):
            in_code_block = not in_code_block
            continue
        # Skip everything inside a fenced code block.
        if in_code_block:
            continue
        # Skip inline-code-only lines (a line that is a single backtick span).
        if stripped_line.startswith("`"):
            continue

        match = RE_TIME_SENSITIVE.search(line)
        if match:
            time_sensitive_found.append((i, match.group(0)))

    if time_sensitive_found:
        # Advisory quality-opinion (skills MAY legitimately cite versions/dates) →
        # WARNING, not blocking MINOR. (audit WARNING agent #7)
        # Report first 3 occurrences
        for line_num, text in time_sensitive_found[:3]:
            display_line = line_num + line_offset
            report.warning(
                f"Line {display_line}: Time-sensitive information may become stale: '{text}'",
                "SKILL.md",
                line=display_line,
                category="Content Quality",
            )

        if len(time_sensitive_found) > 3:
            report.warning(
                f"Found {len(time_sensitive_found)} time-sensitive references total (showing first 3)",
                "SKILL.md",
                category="Content Quality",
            )


def validate_string_substitutions(body: str, report: ValidationReport) -> None:
    """Validate string substitution patterns (skills.md: $ARGUMENTS, $N, ${CLAUDE_SESSION_ID}).

    Detects and validates the usage of Claude Code's string substitution variables.
    """
    # Check for $ARGUMENTS usage
    arguments_matches = RE_ARGUMENTS_VAR.findall(body)
    if arguments_matches:
        report.info(
            f"Skill uses $ARGUMENTS variable ({len(arguments_matches)} occurrence(s))",
            "SKILL.md",
            category="String Substitutions",
        )

    # Check for $ARGUMENTS[N] usage
    indexed_matches = RE_ARGUMENTS_INDEX.findall(body)
    if indexed_matches:
        indices = set(indexed_matches)
        report.info(
            f"Skill uses indexed arguments: $ARGUMENTS[{', '.join(sorted(indices))}]",
            "SKILL.md",
            category="String Substitutions",
        )

    # Check for $N shorthand usage
    shorthand_matches = RE_SHORTHAND_ARG.findall(body)
    if shorthand_matches:
        shorthand_indices = sorted(set(shorthand_matches))
        report.info(
            f"Skill uses shorthand arguments: ${', $'.join(shorthand_indices)}",
            "SKILL.md",
            category="String Substitutions",
        )

    # Check for ${CLAUDE_SESSION_ID} usage
    session_id_matches = RE_SESSION_ID_VAR.findall(body)
    if session_id_matches:
        report.info(
            f"Skill uses ${{CLAUDE_SESSION_ID}} ({len(session_id_matches)} occurrence(s))",
            "SKILL.md",
            category="String Substitutions",
        )

    # Check for ${CLAUDE_SKILL_DIR} usage
    skill_dir_matches = RE_SKILL_DIR_VAR.findall(body)
    if skill_dir_matches:
        report.info(
            f"Skill uses ${{CLAUDE_SKILL_DIR}} ({len(skill_dir_matches)} occurrence(s))",
            "SKILL.md",
            category="String Substitutions",
        )

    # Check for unknown ${VAR} references (v2.26.0 — no false positives).
    #
    # The check fires only on `${VAR}` references that appear in PROSE and
    # name a variable that is neither a Claude Code platform env var nor a
    # skill-local shell variable defined in one of the skill's own code
    # blocks. Three things must be stripped or collected before the check:
    #
    # 1. Triple-backtick fenced blocks — stripped entirely (their content
    #    is example code, not user-facing prose).
    # 2. Inline backtick content — also stripped. Authors write
    #    `` `${MERGE_SCRIPT}` `` in prose to mean "this is a shell variable,
    #    not a platform env var", and that should not trip the check.
    # 3. Skill-local assignments — before stripping fences, scan all code
    #    blocks for `VAR=value`, `export VAR=...`, and `local VAR=...`
    #    lines and collect the variable names. Those names are then
    #    whitelisted alongside the platform env vars.
    #
    # Uses is_valid_plugin_env_var so the canonical env vars and the
    # dynamic CLAUDE_PLUGIN_OPTION_<KEY> pattern are accepted.
    fenced_blocks = re.findall(r"```[\s\S]*?```", body)
    skill_local_vars: set[str] = set()
    # Match: `VAR=...`, `export VAR=...`, `local VAR=...`, `declare VAR=...`
    # Anchored to line start (possibly after whitespace). Variable must be
    # shell-style (uppercase + underscores + digits, starting with letter/_).
    assignment_re = re.compile(
        r"(?m)^[ \t]*(?:export[ \t]+|local[ \t]+|declare[ \t]+[^=\n]*?[ \t])?([A-Za-z_][A-Za-z0-9_]*)=",
    )
    for block in fenced_blocks:
        skill_local_vars.update(assignment_re.findall(block))

    # Strip fenced blocks AND inline backticks before collecting candidate
    # references. Inline backticks are stripped with a non-greedy pattern
    # so each pair of backticks closes correctly.
    body_no_fences = re.sub(r"```[\s\S]*?```", "", body)
    body_prose_only = re.sub(r"`[^`\n]*`", "", body_no_fences)

    all_braced_vars = RE_BRACED_VAR.findall(body_prose_only)
    # De-duplicate so a single unknown var does not emit N warnings
    for var_name in sorted(set(all_braced_vars)):
        if is_valid_plugin_env_var(var_name):
            continue
        if var_name in skill_local_vars:
            continue
        report.warning(
            f"Unknown variable reference: ${{{var_name}}}. "
            f"Valid platform variables: {', '.join(f'${{{v}}}' for v in sorted(VALID_PLUGIN_ENV_VARS))} "
            "(or any CLAUDE_PLUGIN_OPTION_<KEY>). "
            f"If ${{{var_name}}} is a shell variable defined inside a "
            f"code block, the check will accept it once it's assigned "
            f"(VAR=..., export VAR=..., or local VAR=...) somewhere in "
            f"SKILL.md. If it's documentation-only, wrap the reference "
            f"in backticks (`${{{var_name}}}`) so the validator treats "
            f"it as code, not prose.",
            "SKILL.md",
            category="String Substitutions",
        )


def validate_dynamic_context(body: str, report: ValidationReport) -> None:
    """Validate dynamic context injection (!`command` syntax).

    Detects correct usage and flags broken patterns where backticks are missing.
    The correct syntax is !`command` — both backticks are required for Claude Code
    to execute the command and inject its output before sending to the LLM.
    """
    # Check for correct !`command` syntax
    dynamic_matches = RE_DYNAMIC_CONTEXT.findall(body)
    if dynamic_matches:
        report.info(
            f"Skill uses dynamic context injection (! syntax): {len(dynamic_matches)} occurrence(s)",
            "SKILL.md",
            category="Dynamic Context",
        )

    # Strip code fence blocks and inline code spans to avoid false positives
    body_no_fences = re.sub(r"```[\s\S]*?```", "", body)  # fenced code blocks
    body_no_fences = re.sub(r"`[^`\n]+`", "", body_no_fences)  # inline code spans

    # Check for broken pattern: !command with ONE backtick (opening or closing, but not both)
    one_backtick_matches = RE_BANG_ONE_BACKTICK.findall(body_no_fences)
    for match in one_backtick_matches:
        match_stripped = match.strip()
        # Skip if inside a markdown inline code span (already backtick-wrapped)
        if not match_stripped:
            continue
        report.major(
            f"Broken dynamic context injection — missing backtick: '{match_stripped}'. "
            "Correct syntax: !`command` (both backticks required). "
            "Without proper backticks, the command won't execute.",
            "SKILL.md",
            category="Dynamic Context",
        )

    # Check for potential !command without any backticks (user may have forgotten both)
    # Look for patterns like "= !command args" or standalone "!command args" at line start
    # Only flag lines that look like shell commands (start with known command words)
    shell_command_words = {
        "bash",
        "sh",
        "python",
        "python3",
        "node",
        "npm",
        "npx",
        "uv",
        "pip",
        "git",
        "gh",
        "curl",
        "wget",
        "cat",
        "grep",
        "ruff",
        "mypy",
        "pytest",
        "eslint",
        "tsc",
        "cargo",
        "go",
        "make",
        "docker",
        "kubectl",
    }
    for line in body_no_fences.splitlines():
        stripped = line.strip()
        # Pattern: "SOMETHING = !command" or line starting with "!command"
        bang_pos = stripped.find("!")
        if bang_pos < 0:
            continue
        after_bang = stripped[bang_pos + 1 :].strip()
        # Skip if backtick follows the bang (correct or partially correct syntax)
        if after_bang.startswith("`"):
            continue
        # Skip markdown headings/lists that happen to contain !
        if stripped.startswith(("#", "-", "*", ">")):
            continue
        # Check if the word after ! looks like a shell command
        first_word = after_bang.split()[0].lower() if after_bang.split() else ""
        if first_word in shell_command_words:
            report.warning(
                f"Possible missing backticks in dynamic context injection: '{stripped[:80]}'. "
                "If this is meant to execute a command, use !`command` syntax (both backticks required).",
                "SKILL.md",
                category="Dynamic Context",
            )

    # Check for ultrathink keyword
    ultrathink_matches = RE_ULTRATHINK.findall(body)
    if ultrathink_matches:
        report.info(
            "Skill contains 'ultrathink' keyword (enables extended thinking)",
            "SKILL.md",
            category="Dynamic Context",
        )


def validate_content_patterns(body: str, report: ValidationReport, strict_mode: bool = False) -> None:
    """Validate content quality patterns (best practices: checklists, examples, workflows).

    Detects and validates the presence of recommended content patterns.
    """
    # Check for checklist patterns ([ ] and [x]).
    # Issue #16 category I: a numbered-prose step list ("1. Do X. 2. Do Y. ...")
    # is ALSO a valid Instructions format. Both formats describe ordered
    # workflows; the distinction is purely cosmetic. Accept either.
    #
    # Severity: MINOR — fires on every skill, NOT gated on strict_mode.
    # Without a checklist (or numbered-prose equivalent), neither the
    # skill itself nor any consumer (an agent, a command, another
    # reference file) can detect when the skill's goal has been
    # accomplished. The progressive-discovery algorithm uses these
    # ordered steps to drive the "did I finish?" check. A skill without
    # one is genuinely incomplete, not just stylistically off, so the
    # rule must fire universally.
    checklist_matches = RE_CHECKLIST.findall(body)
    if checklist_matches:
        report.passed(
            f"Skill uses checklist pattern ({len(checklist_matches)} checkbox(es))",
            "SKILL.md",
            category="Content Patterns",
        )
    elif has_numbered_prose_steps(body):
        report.passed(
            "Skill uses numbered-prose step list (valid alternative to checkboxes)",
            "SKILL.md",
            category="Content Patterns",
        )
    else:
        # Advisory quality-opinion (many valid skills have no checklist) →
        # WARNING, not blocking MINOR. (audit WARNING agent #7)
        report.warning(
            "No checklist or numbered-prose step list found — without one, "
            "neither the skill nor any consumer can detect when the skill's "
            "goal has been accomplished. Add either '- [ ]' checkboxes OR "
            "'1. step' numbered prose covering the workflow's terminating "
            "conditions.",
            "SKILL.md",
            category="Content Patterns",
        )

    # Check for examples pattern (input/output blocks)
    example_matches = RE_INPUT_OUTPUT.findall(body)
    code_blocks = RE_EXAMPLE_BLOCK.findall(body)
    if example_matches or code_blocks:
        example_count = len(example_matches) + len(code_blocks)
        report.passed(
            f"Skill includes examples ({example_count} pattern(s) found)",
            "SKILL.md",
            category="Content Patterns",
        )
    elif strict_mode:
        report.minor(
            "No clear input/output examples found (best practice: include concrete examples)",
            "SKILL.md",
            category="Content Patterns",
        )

    # Check for workflow numbered steps
    workflow_matches = RE_WORKFLOW_STEPS.findall(body)
    if len(workflow_matches) >= 3:
        report.passed(
            f"Skill includes numbered workflow steps ({len(workflow_matches)} steps found)",
            "SKILL.md",
            category="Content Patterns",
        )
    elif strict_mode and ("workflow" in body.lower() or "step" in body.lower()):
        report.minor(
            "Workflow mentioned but few numbered steps found (best practice: use 1. 2. 3. format)",
            "SKILL.md",
            category="Content Patterns",
        )

    # Check for feedback loop pattern (validate → fix)
    feedback_matches = RE_FEEDBACK_LOOP.findall(body)
    if feedback_matches:
        report.passed(
            f"Skill includes feedback loop pattern ({len(feedback_matches)} occurrence(s))",
            "SKILL.md",
            category="Content Patterns",
        )

    # Check for "Copy this checklist" phrase for complex workflows (best practices lines 410, 452)
    has_checklist = bool(checklist_matches)
    has_copy_phrase = bool(RE_CHECKLIST_COPY_PHRASE.search(body))

    if has_checklist and has_copy_phrase:
        report.passed(
            "Skill includes copyable checklist with 'Copy this checklist' phrase",
            "SKILL.md",
            category="Content Patterns",
        )
    elif has_checklist and not has_copy_phrase and len(workflow_matches) >= 3:
        # Complex workflow with checklist but missing the copy phrase — advisory
        # quality-opinion → WARNING, not blocking MINOR. (audit WARNING agent #7)
        report.warning(
            "Checklist found but missing 'Copy this checklist and track your progress' phrase "
            "(best practice for complex workflows)",
            "SKILL.md",
            category="Content Patterns",
        )

    # Check for template patterns (best practices lines 585-634)
    has_strict_template = bool(RE_TEMPLATE_STRICT.search(body))
    has_flexible_template = bool(RE_TEMPLATE_FLEXIBLE.search(body))

    if has_strict_template:
        report.passed(
            "Skill includes strict output template ('ALWAYS use this template')",
            "SKILL.md",
            category="Content Patterns",
        )
    elif has_flexible_template:
        report.passed(
            "Skill includes flexible output template guidance",
            "SKILL.md",
            category="Content Patterns",
        )


def validate_package_dependencies(body: str, report: ValidationReport) -> None:
    """Validate package dependency listings (best practices: document pip install, npm install).

    Detects and validates the presence of package installation instructions.
    """
    package_matches = RE_PACKAGE_INSTALL.findall(body)
    if package_matches:
        report.passed(
            f"Skill documents package dependencies ({len(package_matches)} install command(s))",
            "SKILL.md",
            category="Dependencies",
        )

        # List unique package managers found
        managers = set()
        for match in package_matches:
            if "pip" in match.lower():
                managers.add("pip")
            elif "npm" in match.lower():
                managers.add("npm")
            elif "yarn" in match.lower():
                managers.add("yarn")
            elif "cargo" in match.lower():
                managers.add("cargo")
            elif "go" in match.lower():
                managers.add("go")
            elif "brew" in match.lower():
                managers.add("brew")

        if managers:
            report.info(
                f"Package managers referenced: {', '.join(sorted(managers))}",
                "SKILL.md",
                category="Dependencies",
            )


def validate_resource_references(skill_path: Path, body: str, report: ValidationReport) -> None:
    """Validate that referenced scripts/resources exist."""
    # Check {baseDir}/scripts/... references
    for match in RE_BASEDIR_SCRIPTS.finditer(body):
        rel_path = match.group(1)
        script_path = skill_path / "scripts" / rel_path
        if not script_path.exists():
            report.major(
                f"Referenced script not found: '{{baseDir}}/scripts/{rel_path}'",
                "SKILL.md",
                category="Resource References",
            )
        else:
            report.passed(f"Script exists: scripts/{rel_path}", category="Resource References")

    # Check {baseDir}/references/... references
    for match in RE_BASEDIR_REFERENCES.finditer(body):
        rel_path = match.group(1)
        ref_path = skill_path / "references" / rel_path
        if not ref_path.exists():
            report.major(
                f"Referenced file not found: '{{baseDir}}/references/{rel_path}'",
                "SKILL.md",
                category="Resource References",
            )
        else:
            report.passed(f"Reference exists: references/{rel_path}", category="Resource References")

    # Check markdown links to local files
    local_refs = re.findall(r"\[([^\]]+)\]\(([^)]+)\)", body)
    checked_files: set[str] = set()  # Track files we've already validated
    for _, link_target in local_refs:
        if link_target.startswith(("http://", "https://", "mailto:", "#", "{")):
            continue
        # Handle anchor links (e.g., "references/file.md#section-name")
        file_path = link_target.split("#")[0] if "#" in link_target else link_target
        # Skip if we've already checked this file
        if file_path in checked_files:
            continue
        checked_files.add(file_path)

        # Parent-traversal (`../`) handling. SECURITY (TRDD-02e1672b): CPV
        # decides this from a DETERMINISTIC structural fact — does the resolved
        # reference ESCAPE the plugin root? — NEVER from a plugin-declared
        # allow-list (a plugin must not be able to self-exempt). A `../` that
        # stays inside the plugin is a benign within-plugin sibling reference
        # (the target ships with the plugin and is itself scanned); a `../`
        # that escapes the plugin root is a real portability/traversal hazard.
        # The within-vs-escaping test is purely lexical (os.path.normpath), so
        # it cannot be deceived by content the way a name/keyword heuristic can.
        if "../" in file_path:
            skills_root = skill_path.parent
            plugin_root_str = os.path.normpath(str(skills_root.parent))
            resolved_str = os.path.normpath(os.path.join(str(skill_path), file_path))
            escapes_plugin = not (resolved_str == plugin_root_str or resolved_str.startswith(plugin_root_str + os.sep))
            if escapes_plugin:
                report.major(
                    f"Reference uses parent traversal that ESCAPES the plugin root: "
                    f"{file_path} — a skill must not reference paths outside the plugin.",
                    "SKILL.md",
                    category="Resource References",
                )
            else:
                report.info(
                    f"Reference uses within-plugin parent traversal: {file_path} — "
                    f"resolves inside the plugin (ships together); harmless, though "
                    f"the skill is not standalone-portable if copied alone.",
                    "SKILL.md",
                    category="Resource References",
                )
            continue

        ref_path = skill_path / file_path
        if not ref_path.exists():
            report.major(
                f"Referenced file not found: {file_path}",
                "SKILL.md",
                category="Resource References",
            )
        else:
            report.passed(f"Referenced file exists: {file_path}", "SKILL.md", category="Resource References")


def _check_context_fork_self_recursion(
    skill_path: Path,
    frontmatter: dict[str, Any],
    body: str,
    report: ValidationReport,
    line_offset: int = 0,
) -> None:
    """v2.1.145: detect a `context: fork` skill that invokes itself via Skill().

    Background: the CC v2.1.145 changelog fixed an infinite loop where
    a `context: fork` skill could repeatedly re-invoke itself instead
    of running. The runtime bug is fixed but the antipattern remains
    almost always unintentional — emit MINOR so authors restructure
    into helpers.

    Resolution strategy for the skill's "self" name:

    1. Skill's own frontmatter ``name:`` field (canonical).
    2. Skill directory name (fallback when frontmatter name is missing).
    3. Plugin namespace from the nearest ``.claude-plugin/plugin.json``.

    Matched invocation patterns (in body):
    - ``Skill({skill: "<name>"})`` (bare name)
    - ``Skill({skill: "<plugin>:<name>"})`` (fully-qualified)

    NOTE: the ``/<name>`` slash-command form is intentionally NOT matched — a
    bare ``/<name>`` regex would false-fire on ordinary prose paths and option
    lists. Only the explicit ``skill: "<name>"`` invocation is detected.
    (audit NIT agent #11 — docstring now matches the implementation.)

    The matcher itself was PROMOTED to ``cpv_agent_closure`` (TRDD-7KS7KP7U,
    spec §2) and is imported back here, so the ``skill:``-key grammar has
    exactly one definition shared with the agent-closure resolver.
    """
    skill_name = frontmatter.get("name") or skill_path.name
    if not isinstance(skill_name, str) or not skill_name:
        return  # Can't resolve self-identity — nothing to match against.

    # Walk up to the nearest plugin manifest for namespace qualifier.
    plugin_name: str | None = None
    cursor = skill_path.parent
    for _ in range(6):  # bounded walk
        manifest = cursor / ".claude-plugin" / "plugin.json"
        if manifest.is_file():
            try:
                plugin_name = json.loads(manifest.read_text(encoding="utf-8")).get("name")
            except (OSError, json.JSONDecodeError):
                pass
            break
        if cursor.parent == cursor:
            break
        cursor = cursor.parent

    # Build matcher patterns. Skill() body invocations show up in many
    # shapes; cover the documented forms. Single + double quotes both.
    qualified = f"{plugin_name}:{skill_name}" if plugin_name else None
    candidates: list[str] = [skill_name]
    if qualified:
        candidates.append(qualified)
    # ONE grammar: the matcher (including the escaping of regex metachars in the
    # name) lives in cpv_agent_closure. A local copy here would drift from the
    # closure resolver's idea of what a Skill() invocation looks like.
    from cpv_agent_closure import skill_object_invocation_matcher  # noqa: PLC0415

    matchers = [skill_object_invocation_matcher(c) for c in candidates]
    # Strip markdown code fences (``` ... ```) before scanning — documented
    # "how to invoke this skill" examples inside fences are NOT runtime
    # self-recursion. Replace fences with newlines so line numbers stay
    # roughly accurate.
    body_no_fences = re.sub(r"```[\s\S]*?```", lambda m: "\n" * m.group(0).count("\n"), body)
    for matcher in matchers:
        m = matcher.search(body_no_fences)
        if m:
            # body-relative line + frontmatter offset → real SKILL.md line. (audit MAJOR M2)
            line_no = body_no_fences.count("\n", 0, m.start()) + 1 + line_offset
            report.minor(
                f"Skill {skill_name!r} has 'context: fork' AND invokes itself via "
                f"Skill() (pattern: {m.group(0)!r}). CC v2.1.145 fixed an infinite-loop "
                f"bug where this combination recursed instead of running. Even with "
                f"the bug fixed, self-recursion under a forked context is almost always "
                f"unintentional — restructure to call helpers (or another skill) instead.",
                "SKILL.md",
                line=line_no,
                category="Frontmatter",
            )
            return  # One finding is enough per skill — avoid noise.


def validate_directory_structure(skill_path: Path, report: ValidationReport) -> None:
    """Validate skill directory structure."""
    optional_dirs = ["scripts", "examples", "references", "assets", "templates"]

    for dir_name in optional_dirs:
        dir_path = skill_path / dir_name
        if dir_path.is_dir():
            report.passed(f"Optional directory exists: {dir_name}/", category="Structure")

    # Validate scripts directory if it exists
    validate_scripts_directory(skill_path, report)


def validate_scripts_directory(skill_path: Path, report: ValidationReport) -> None:
    """Validate scripts directory (Anthropic docs requirements).

    Checks:
    1. Scripts should be executable
    2. Shell/Python scripts should have proper shebang
    3. Scripts should not have syntax errors (basic check)
    """
    scripts_dir = skill_path / "scripts"
    if not scripts_dir.is_dir():
        return

    for script in scripts_dir.iterdir():
        if not script.is_file():
            continue

        # Check executable scripts
        if script.suffix in {".sh", ".py", ".bash"}:
            # Check executable bit
            if not os.access(script, os.X_OK):
                report.major(
                    f"Script not executable: scripts/{script.name}",
                    f"scripts/{script.name}",
                    category="Scripts",
                )
            else:
                report.passed(
                    f"Script executable: scripts/{script.name}",
                    f"scripts/{script.name}",
                    category="Scripts",
                )

            # Check shebang line
            try:
                content = script.read_text(encoding="utf-8")
                first_line = content.split("\n")[0] if content else ""

                if not first_line.startswith("#!"):
                    report.minor(
                        f"Script lacks shebang line (e.g., #!/usr/bin/env python3): scripts/{script.name}",
                        f"scripts/{script.name}",
                        category="Scripts",
                    )
                else:
                    # Validate shebang is appropriate for file type
                    if script.suffix == ".py" and "python" not in first_line:
                        report.minor(
                            f"Python script has non-Python shebang: {first_line}",
                            f"scripts/{script.name}",
                            category="Scripts",
                        )
                    elif script.suffix in {".sh", ".bash"} and "sh" not in first_line and "bash" not in first_line:
                        report.minor(
                            f"Shell script has non-shell shebang: {first_line}",
                            f"scripts/{script.name}",
                            category="Scripts",
                        )
                    else:
                        report.passed(
                            f"Script has valid shebang: scripts/{script.name}",
                            f"scripts/{script.name}",
                            category="Scripts",
                        )

                    # Check for Python docstring (best practices: scripts should have clear documentation)
                    if script.suffix == ".py":
                        # Look for module docstring (triple quotes near start of file)
                        has_docstring = (
                            '"""' in content[:500]
                            or "'''" in content[:500]
                            or "# " in first_line  # or shebang followed by comment
                        )
                        if not has_docstring:
                            report.minor(
                                f"Python script lacks module docstring: scripts/{script.name} "
                                "(best practice: add '''Description of what script does''')",
                                f"scripts/{script.name}",
                                category="Scripts",
                            )
                        else:
                            report.passed(
                                f"Python script has documentation: scripts/{script.name}",
                                f"scripts/{script.name}",
                                category="Scripts",
                            )
            except (OSError, UnicodeDecodeError) as exc:
                # Narrow the catch and surface the real cause — a bare
                # `except Exception` collapsed a binary file (UnicodeDecodeError)
                # or a permission error (OSError) into a context-free MINOR, and
                # silently swallowed genuine bugs. Unexpected exceptions now
                # propagate (fail-fast). (audit NIT n4)
                report.minor(
                    f"Could not read script scripts/{script.name}: {exc}",
                    f"scripts/{script.name}",
                    category="Scripts",
                )


def validate_reference_files(skill_path: Path, report: ValidationReport) -> None:
    """Validate reference files structure (Anthropic docs requirements).

    Checks:
    1. Reference files > 100 lines should have a table of contents
    2. References should be one level deep (no nested references/ directories)
    """
    refs_dir = skill_path / "references"
    if not refs_dir.is_dir():
        return

    # Check for nested directories (should be one level deep)
    for item in refs_dir.iterdir():
        if item.is_dir():
            # Check if nested dir contains .md files (actual nested references)
            nested_md_files = list(item.glob("*.md"))
            if nested_md_files:
                report.major(
                    f"Nested references directory found: references/{item.name}/ - references should be one level deep",
                    f"references/{item.name}/",
                    category="Structure",
                )
            else:
                # Just an organizational folder (e.g., images/), which is OK
                report.info(
                    f"Subdirectory in references: references/{item.name}/ (OK if for assets)",
                    f"references/{item.name}/",
                    category="Structure",
                )

    # Check reference files for TOC presence (must appear in first 200 chars).
    # Issue #16 category D: only require a TOC for files >=500 lines.
    # Short technique files (TECH-NN-*.md, 100-500 lines) work fine without
    # a TOC because every markdown viewer's outline panel already shows the
    # ## headings. Above 500 lines a TOC genuinely helps navigation.
    #
    # EXEMPT: vendor-doc reference files (e.g. plugins-reference.md,
    # skills-reference.md fetched verbatim from code.claude.com). These are
    # canonical embedded copies; we keep them byte-identical to the upstream
    # so future doc updates produce clean diffs. Forcing CPV's TOC convention
    # on them would mean editing them — exactly what we don't want.
    VENDOR_DOC_NAMES = {"plugins-reference.md", "skills-reference.md"}
    TOC_MIN_LINES = 500
    for ref_file in refs_dir.glob("*.md"):
        if ref_file.name in VENDOR_DOC_NAMES:
            continue
        try:
            content = ref_file.read_text(encoding="utf-8")
            line_count = content.count("\n") + 1
            head = content[:200]  # TOC must be discoverable in the first 200 characters

            # Check for TOC indicators in the first 200 chars
            has_toc_early = bool(
                re.search(r"(?im)^##\s*(contents|table\s+of\s+contents|toc|index)(\s|$)", head)
                or re.search(r"(?m)^-\s*\[.*\]\(#", head)  # Markdown anchor links
                or re.search(r"(?m)^1\.\s+\[.*\]\(#", head)  # Numbered TOC
            )

            if not has_toc_early:
                if line_count < TOC_MIN_LINES:
                    report.info(
                        f"Reference file <{TOC_MIN_LINES} lines without TOC "
                        f"({line_count} lines, OK for short files): "
                        f"references/{ref_file.name}",
                        f"references/{ref_file.name}",
                        category="Reference Files",
                    )
                else:
                    report.minor(
                        f"Reference file has no table of contents in the first 200 characters "
                        f"({line_count} lines): references/{ref_file.name}",
                        f"references/{ref_file.name}",
                        category="Reference Files",
                    )
            else:
                report.passed(
                    f"Reference file has TOC ({line_count} lines): references/{ref_file.name}",
                    f"references/{ref_file.name}",
                    category="Reference Files",
                )
        except (OSError, UnicodeDecodeError) as exc:
            # Narrow the catch and surface the real cause (see validate_scripts_directory).
            # Unexpected exceptions propagate (fail-fast). (audit NIT n4)
            report.minor(
                f"Could not read reference file references/{ref_file.name}: {exc}",
                f"references/{ref_file.name}",
                category="Reference Files",
            )


def validate_pillars(
    skill_path: Path,
    body: str,
    report: ValidationReport,
    include_ninth: bool = False,
) -> None:
    """Validate 8+1 Pillars coverage for lang-* and convert-* skills."""
    skill_name = skill_path.name.lower()

    # Only apply to lang-* and convert-* skills
    if not (skill_name.startswith("lang-") or skill_name.startswith("convert-")):
        report.info(
            "8+1 Pillars validation skipped (only for lang-* and convert-* skills)",
            category="Pillars Coverage",
        )
        return

    # Determine if 9th pillar should be included
    should_include_ninth = include_ninth
    if not should_include_ninth:
        for lang in REPL_CENTRIC_LANGUAGES:
            if lang in skill_name:
                should_include_ninth = True
                break

    pillars_to_check = list(EIGHT_PILLARS)
    if should_include_ninth:
        pillars_to_check.append(NINTH_PILLAR)

    total_score = 0.0
    max_score = len(pillars_to_check)

    for pillar_name, keywords in pillars_to_check:
        # Count keyword occurrences
        keyword_count = 0
        for keyword in keywords:
            keyword_count += len(re.findall(re.escape(keyword), body, re.IGNORECASE))

        # Check for dedicated section
        has_section = bool(re.search(rf"##\s*{re.escape(pillar_name)}", body, re.IGNORECASE))

        # Score: 1.0 = dedicated section with content, 0.5 = mentioned, 0.0 = missing
        if has_section and keyword_count >= 3:
            score = 1.0
            notes = "Full coverage with dedicated section"
        elif keyword_count >= 5:
            score = 1.0
            notes = f"Full coverage ({keyword_count} keyword occurrences)"
        elif keyword_count >= 2:
            score = 0.5
            notes = f"Partial coverage ({keyword_count} keyword occurrences)"
        else:
            score = 0.0
            notes = "Missing or minimal coverage"

        total_score += score
        report.pillar_scores.append(PillarScore(pillar_name, score, notes))

        if score == 0.0:
            report.minor(
                f"Pillar '{pillar_name}' has minimal coverage",
                "SKILL.md",
                category="Pillars Coverage",
            )
        elif score == 0.5:
            report.info(
                f"Pillar '{pillar_name}' has partial coverage",
                "SKILL.md",
                category="Pillars Coverage",
            )
        else:
            report.passed(
                f"Pillar '{pillar_name}' has full coverage",
                "SKILL.md",
                category="Pillars Coverage",
            )

    # Store pillar score in category scores
    pillar_percentage = (total_score / max_score) * 100 if max_score > 0 else 0
    report.category_scores["Pillars Coverage"] = pillar_percentage

    # Threshold checks
    if pillar_percentage < 50:
        report.major(
            f"Pillars coverage is incomplete ({total_score}/{max_score})",
            "SKILL.md",
            category="Pillars Coverage",
        )
    elif pillar_percentage < 75:
        report.minor(
            f"Pillars coverage needs improvement ({total_score}/{max_score})",
            "SKILL.md",
            category="Pillars Coverage",
        )
    else:
        report.passed(
            f"Pillars coverage is good ({total_score}/{max_score})",
            "SKILL.md",
            category="Pillars Coverage",
        )


def calculate_overall_score(report: ValidationReport) -> None:
    """Calculate overall score and grade."""
    # Count results by level
    critical_count = sum(1 for r in report.results if r.level == "CRITICAL")
    major_count = sum(1 for r in report.results if r.level == "MAJOR")
    minor_count = sum(1 for r in report.results if r.level == "MINOR")
    passed_count = sum(1 for r in report.results if r.level == "PASSED")
    total_checks = critical_count + major_count + minor_count + passed_count

    if total_checks == 0:
        report.overall_score = 0.0
        report.grade = "F"
        return

    # Weighted scoring:
    # CRITICAL = 0 points, MAJOR = 1 point, MINOR = 2 points, PASSED = 3 points
    weighted_score = critical_count * 0 + major_count * 1 + minor_count * 2 + passed_count * 3
    max_possible = total_checks * 3

    report.overall_score = (weighted_score / max_possible) * 100 if max_possible > 0 else 0.0
    report.calculate_grade()


# =============================================================================
# Main Validation Function
# =============================================================================


def validate_skill(
    skill_path: Path,
    strict_mode: bool = False,
    strict_openspec: bool = False,
    validate_pillars_flag: bool = False,
    skip_platform_checks: list[str] | None = None,
    skip_dir_name_check: bool = False,
) -> ValidationReport:
    """Validate a complete skill directory.

    Args:
        skill_path: Path to the skill directory
        strict_mode: Enable Nixtla strict mode validation
        strict_openspec: Enable AgentSkills OpenSpec strict validation
        validate_pillars_flag: Enable 8+1 Pillars validation
        skip_platform_checks: List of platforms to skip checks for (e.g., ['windows'])
        skip_dir_name_check: Suppress the frontmatter-name vs directory-name
            match. Set it when validating a root-level SKILL.md (CC v2.1.142):
            the skill's directory IS the plugin root, so the match is N/A.

    Returns:
        ValidationReport with all results
    """
    report = ValidationReport(skill_path=str(skill_path))

    # Check skill directory exists
    if not skill_path.exists():
        report.critical(f"Skill path does not exist: {skill_path}", category="Structure")
        return report

    if not skill_path.is_dir():
        report.critical(f"Skill path is not a directory: {skill_path}", category="Structure")
        return report

    # Validate SKILL.md exists (required)
    if not validate_skill_md_exists(skill_path, report):
        return report

    # Read SKILL.md content
    skill_md = find_skill_md(skill_path)
    if skill_md is None:
        return report
    content = skill_md.read_text(encoding="utf-8")

    # Parse frontmatter
    frontmatter = validate_frontmatter_structure(content, report)
    # Capture fm_end_line: body-scoped scanners count lines from the body (which
    # starts AFTER the closing `---`), so they must add this offset to report a
    # FILE-relative SKILL.md line. body line 1 == file line (fm_end_line + 1), so
    # display_line = body_line + fm_end_line. (audit MAJOR M2)
    _, body, fm_end_line = parse_frontmatter(content)

    if frontmatter is not None:
        # Validate field whitelist
        validate_field_whitelist(frontmatter, report, strict_openspec)

        # Validate individual frontmatter fields
        validate_name_field(
            frontmatter, skill_path.name, report, strict_openspec, skip_dir_name_check=skip_dir_name_check, body=body
        )
        validate_description_field(frontmatter, body, report, strict_mode)
        validate_context_field(frontmatter, report)
        validate_agent_field(frontmatter, report)
        validate_boolean_field(frontmatter, "user-invocable", report)
        validate_boolean_field(frontmatter, "disable-model-invocation", report)
        # CPV-P2-m6: skills.md L414 documents `disableSkillShellExecution` as a
        # boolean settings.json key. It is NOT a skill-frontmatter field; if a
        # plugin puts it in SKILL.md frontmatter it is a misuse pattern. Accept
        # it leniently as a boolean (it's still typed correctly) but nudge
        # authors that this belongs in settings.json, not in frontmatter.
        if "disableSkillShellExecution" in frontmatter:
            validate_boolean_field(frontmatter, "disableSkillShellExecution", report)
            report.minor(
                "'disableSkillShellExecution' is a settings.json key (skills.md L414), "
                "not a skill frontmatter field. Move it to the project or user "
                "settings.json so Claude Code actually reads it.",
                "SKILL.md",
                category="Frontmatter",
            )
        validate_allowed_tools_field(frontmatter, report, strict_mode, strict_openspec)
        # TRDD-94e06820: the body must not invoke a tool the declared field does
        # not grant — that call fails silently at runtime. Skipped when the field
        # is absent (all tools allowed).
        from cpv_tool_permission_match import (
            validate_body_tool_consistency,  # noqa: PLC0415
        )

        validate_body_tool_consistency(
            frontmatter.get("allowed-tools"), body, report, filename="SKILL.md", field_name="allowed-tools"
        )
        validate_metadata_field(frontmatter, report)

        # New frontmatter field validations (Phase 2)
        validate_compatibility_field(frontmatter, report)
        validate_license_field(frontmatter, report)
        validate_argument_hint_field(frontmatter, report)
        validate_model_field(frontmatter, report)
        validate_hooks_field(frontmatter, report)
        validate_effort_field(frontmatter, report)
        validate_shell_field(frontmatter, report)
        validate_paths_field(frontmatter, report)

        # Unreachable skill check: both disable-model-invocation and user-invocable:false
        # means neither the user nor Claude can invoke this skill
        dmi = frontmatter.get("disable-model-invocation", False)
        ui = frontmatter.get("user-invocable", True)  # default is True per spec
        if dmi is True and ui is False:
            report.major(
                "Skill is unreachable: 'disable-model-invocation: true' prevents Claude from loading it, "
                "and 'user-invocable: false' hides it from the / menu. "
                "No one can invoke this skill. Remove one of these flags.",
                "SKILL.md",
                category="Frontmatter",
            )

        # context:fork without actionable task content
        if frontmatter.get("context") == "fork" and body.strip():
            # Check if body has actionable verbs (steps, commands, instructions)
            body_lower = body.lower()
            action_indicators = [
                "1.",
                "2.",
                "step",
                "run ",
                "execute",
                "create",
                "build",
                "deploy",
                "check",
                "fix",
                "find",
                "analyze",
                "generate",
                "implement",
            ]
            has_actions = any(ind in body_lower for ind in action_indicators)
            if not has_actions:
                report.warning(
                    "Skill has 'context: fork' but content looks like guidelines, not an actionable task. "
                    "Forked subagents need explicit step-by-step instructions — guidelines without a task "
                    "will cause the subagent to return without meaningful output.",
                    "SKILL.md",
                    category="Frontmatter",
                )

        # v2.1.145: context: fork skill self-recursion detection.
        # The v2.1.145 changelog notes "Fixed an infinite loop where a
        # skill using `context: fork` could repeatedly re-invoke itself
        # instead of running." Even with the runtime bug fixed, self-
        # recursion under a forked context is almost always unintentional
        # — flag it as MINOR so authors restructure into helpers.
        if frontmatter.get("context") == "fork":
            _check_context_fork_self_recursion(skill_path, frontmatter, body, report, line_offset=fm_end_line)

    # Validate token budget (line count + token-based body limit).
    validate_token_budget(content, body, report)

    # Validate required sections (Nixtla strict mode)
    validate_required_sections(body, report, strict_mode)

    # Validate path formats
    validate_path_formats(body, report, skip_platform_checks, line_offset=fm_end_line)

    # Validate MCP tool references (Anthropic docs: use qualified format)
    validate_mcp_tool_references(body, report, line_offset=fm_end_line)

    # Validate time-sensitive information (Anthropic docs: avoid stale dates/versions)
    validate_time_sensitive_info(body, report, line_offset=fm_end_line)

    # Validate string substitutions (skills.md: $ARGUMENTS, $N, ${CLAUDE_SESSION_ID})
    validate_string_substitutions(body, report)

    # Validate dynamic context injection (skills.md: `!`command`` syntax)
    validate_dynamic_context(body, report)

    # Validate content patterns (best practices: checklists, examples, workflows, feedback loops)
    validate_content_patterns(body, report, strict_mode)

    # Validate package dependencies (best practices: pip install, npm install)
    validate_package_dependencies(body, report)

    # Validate resource references
    validate_resource_references(skill_path, body, report)

    # Validate directory structure
    validate_directory_structure(skill_path, report)

    # Validate reference files (TOC and nesting depth - Anthropic docs)
    validate_reference_files(skill_path, report)

    # Validate TOC embedding — SKILL.md must embed TOCs from referenced .md files
    if skill_md is not None:
        # Issue #51: when the body already exceeds the token cap, demote the
        # TOC-completeness findings to NIT — embedding more TOC content would
        # only deepen the size MAJOR. Use the SAME body + estimator + strict-`>`
        # comparison as the body token gate (check_token_limit) so the demotion
        # predicate matches the size-MAJOR predicate exactly (no off-by-one).
        body_over_cap = estimate_tokens(body).tokens > SKILL_BODY_TOKEN_LIMIT
        validate_toc_embedding(content, skill_md, skill_path, report, body_over_token_cap=body_over_cap)

    # Validate 8+1 Pillars (optional)
    if validate_pillars_flag:
        validate_pillars(skill_path, body, report)

    # Calculate overall score and grade
    calculate_overall_score(report)

    return report


# =============================================================================
# Output Functions
# =============================================================================


def scan_one_skill(
    skill_dir: Path,
    *,
    strict_mode: bool = True,
    strict_openspec: bool = False,
    validate_pillars_flag: bool = False,
    skip_platform_checks: list[str] | None = None,
    skip_dir_name_check: bool = False,
) -> list[dict]:
    """Top-level pickleable per-skill scan callable for ``parallel_scan``.

    Task #384: ``validate_plugin.validate_skills`` (validate_plugin.py:3148)
    walks ``plugin/skills/<name>/`` serially today; with this shim the same
    walk can fan out across CPU cores via
    ``cpv_parallel_runner.parallel_scan``. The harness requires a top-level
    importable callable taking exactly one positional ``Path`` arg, so the
    flags below are KEYWORD-ONLY: a parallel-scan caller binds them with
    ``functools.partial`` (or uses the defaults — which match what
    ``validate_plugin.validate_skills`` passes today: strict_mode=True,
    strict_openspec=False, pillars enabled iff dir name starts with
    ``lang-`` / ``convert-``).

    Findings are serialised to plain dicts via the existing ``to_dict()``
    contract so the harness only carries pickleable primitives across
    process boundaries (see ``validate_skill.scan_one_skill`` for the
    full rationale — same contract, same shape, same reconstruction path
    on the aggregator side).

    Args:
        skill_dir: Path to the skill directory (must contain SKILL.md).
        strict_mode: Enable Nixtla strict mode validation (default True
            to match validate_plugin.validate_skills callsite).
        strict_openspec: Enable AgentSkills OpenSpec strict whitelist
            (default False — same as the validate_plugin callsite).
        validate_pillars_flag: Enable 8+1 Pillars validation (parallel
            callers should set this iff ``skill_dir.name`` starts with
            ``lang-`` or ``convert-`` — that's the existing serial
            policy in validate_plugin.py:3155).
        skip_platform_checks: Optional list of platforms to skip
            platform-specific checks for (e.g. ``["windows"]``).
        skip_dir_name_check: Suppress the frontmatter-name vs
            directory-name match (set True only for root-level SKILL.md
            on CC v2.1.142 plugins — see validate_skill_comprehensive
            docstring).

    Returns:
        List of finding dicts in append order. Each dict carries at
        minimum ``level`` + ``message`` and optionally ``file`` /
        ``line`` / ``category`` / ``suggestion`` / ``fixable`` / ``fix_id``
        (the full set surfaced by ComprehensiveValidationResult.to_dict()).
    """
    report = validate_skill(
        skill_dir,
        strict_mode=strict_mode,
        strict_openspec=strict_openspec,
        validate_pillars_flag=validate_pillars_flag,
        skip_platform_checks=skip_platform_checks,
        skip_dir_name_check=skip_dir_name_check,
    )
    return [r.to_dict() for r in report.results]


def print_results(report: ValidationReport, verbose: bool = False) -> None:
    """Print validation results in human-readable format."""
    colors = COLORS

    # Count by level
    counts = {"CRITICAL": 0, "MAJOR": 0, "MINOR": 0, "NIT": 0, "WARNING": 0, "INFO": 0, "PASSED": 0}
    for r in report.results:
        counts[r.level] += 1

    # Print header
    print("\n" + "=" * 70)
    print(f"Skill Validation: {report.skill_path}")
    print("=" * 70)

    # Print score
    score_color = "\033[92m" if report.overall_score >= 80 else "\033[93m" if report.overall_score >= 60 else "\033[91m"
    print(f"\n{colors['BOLD']}Score:{colors['RESET']} {score_color}{report.overall_score:.1f}/100{colors['RESET']}")

    # Print summary
    print("\nSummary:")
    print(f"  {colors['CRITICAL']}CRITICAL: {counts['CRITICAL']}{colors['RESET']}")
    print(f"  {colors['MAJOR']}MAJOR:    {counts['MAJOR']}{colors['RESET']}")
    print(f"  {colors['MINOR']}MINOR:    {counts['MINOR']}{colors['RESET']}")
    # Surface WARNING/NIT counts whenever present so the Score/grade signal isn't
    # misleading: this validator emits many non-blocking WARNINGs, and the grade
    # (derived only from CRITICAL/MAJOR/MINOR/PASSED) can read "A" while the
    # report carries dozens of WARNINGs. Shown only when nonzero to keep a clean
    # skill's summary tidy. (audit NIT n5)
    if counts["WARNING"]:
        print(f"  {colors['WARNING']}WARNING:  {counts['WARNING']}{colors['RESET']}")
    if counts["NIT"]:
        print(f"  {colors['NIT']}NIT:      {counts['NIT']}{colors['RESET']}")
    if verbose:
        print(f"  {colors['INFO']}INFO:     {counts['INFO']}{colors['RESET']}")
        print(f"  {colors['PASSED']}PASSED:   {counts['PASSED']}{colors['RESET']}")

    # Print pillar scores if available
    if report.pillar_scores:
        print("\nPillars Coverage:")
        for ps in report.pillar_scores:
            score_color = (
                colors["PASSED"] if ps.score == 1.0 else (colors["MINOR"] if ps.score == 0.5 else colors["MAJOR"])
            )
            score_symbol = "✓" if ps.score == 1.0 else ("~" if ps.score == 0.5 else "✗")
            print(f"  {score_color}{score_symbol} {ps.name}: {ps.score}/1.0{colors['RESET']} - {ps.notes}")

    # Print details by category
    print("\nDetails:")
    categories_seen: set[str] = set()
    for r in report.results:
        if r.level == "PASSED" and not verbose:
            continue
        if r.level == "INFO" and not verbose:
            continue

        # Print category header if new (category only exists on ComprehensiveValidationResult)
        if isinstance(r, ComprehensiveValidationResult) and r.category and r.category not in categories_seen:
            categories_seen.add(r.category)
            print(f"\n  {colors['BOLD']}[{r.category}]{colors['RESET']}")

        color = colors[r.level]
        reset = colors["RESET"]
        file_info = f" ({r.file})" if r.file else ""
        line_info = f":{r.line}" if r.line else ""
        print(f"    {color}[{r.level}]{reset} {r.message}{file_info}{line_info}")

    # Print final status
    print("\n" + "-" * 70)
    if report.exit_code == 0:
        print(f"{colors['PASSED']}✓ Skill validation passed (Grade {report.grade}){colors['RESET']}")
    elif report.exit_code == 1:
        print(f"{colors['CRITICAL']}✗ CRITICAL issues - skill will not work (Grade {report.grade}){colors['RESET']}")
    elif report.exit_code == 2:
        print(f"{colors['MAJOR']}✗ MAJOR issues - significant problems (Grade {report.grade}){colors['RESET']}")
    else:
        print(f"{colors['MINOR']}! MINOR issues - may affect UX (Grade {report.grade}){colors['RESET']}")

    print()


def print_json(report: ValidationReport) -> None:
    """Print validation results as JSON."""
    output = {
        "skill_path": report.skill_path,
        "exit_code": report.exit_code,
        "overall_score": round(report.overall_score, 2),
        "grade": report.grade,
        "counts": {
            "critical": sum(1 for r in report.results if r.level == "CRITICAL"),
            "major": sum(1 for r in report.results if r.level == "MAJOR"),
            "minor": sum(1 for r in report.results if r.level == "MINOR"),
            # WARNING + NIT were omitted — this validator now emits both heavily
            # (agent #7 recalibration), so JSON consumers saw an incomplete
            # count, inconsistent with print_results. (audit MINOR agent #9)
            "warning": sum(1 for r in report.results if r.level == "WARNING"),
            "nit": sum(1 for r in report.results if r.level == "NIT"),
            "info": sum(1 for r in report.results if r.level == "INFO"),
            "passed": sum(1 for r in report.results if r.level == "PASSED"),
        },
        "pillar_scores": [{"name": ps.name, "score": ps.score, "notes": ps.notes} for ps in report.pillar_scores],
        "category_scores": report.category_scores,
        "results": [
            {
                "level": r.level,
                "message": r.message,
                "file": r.file,
                "line": r.line,
                "category": r.category if isinstance(r, ComprehensiveValidationResult) else None,
            }
            for r in report.results
        ],
    }
    print(json.dumps(output, indent=2))


# =============================================================================
# Main Entry Point
# =============================================================================


def main() -> int:
    """Main entry point."""
    from cpv_validation_common import launcher_epilog

    parser = argparse.ArgumentParser(
        description="Comprehensive skill validator with 190+ validation rules",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=launcher_epilog("skill"),
    )
    parser.add_argument("skill_path", help="Path to the skill directory")
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show all results including passed checks",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Enable Nixtla strict mode (required sections, description quality)",
    )
    parser.add_argument(
        "--openspec",
        action="store_true",
        help="Enable AgentSkills OpenSpec strict mode (field whitelist)",
    )
    parser.add_argument(
        "--pillars",
        action="store_true",
        help="Enable 8+1 Pillars validation (for lang-* and convert-* skills)",
    )
    parser.add_argument(
        "--report", type=str, default=None, help="Save detailed report to file, print only summary to stdout"
    )
    args = parser.parse_args()

    skill_path = Path(args.skill_path).resolve()

    if not skill_path.exists():
        print(f"Error: {skill_path} does not exist", file=sys.stderr)
        return 1

    if not skill_path.is_dir():
        print(f"Error: {skill_path} is not a directory (expected a skill directory)", file=sys.stderr)
        return 1

    # Verify content type — skill directory must contain SKILL.md
    if not (skill_path / "SKILL.md").exists() and not (skill_path / "skill.md").exists():
        print(
            f"Error: No SKILL.md found in {skill_path}\nA valid skill directory must contain a SKILL.md file.",
            file=sys.stderr,
        )
        return 1

    report = validate_skill(
        skill_path,
        strict_mode=args.strict,
        strict_openspec=args.openspec,
        validate_pillars_flag=args.pillars,
    )

    # Fail-loud deprecation (TRDD-021250b5): warn ONCE per standalone run if the
    # parent plugin.json still declares the removed cpv.* size-override keys.
    # Whole-plugin runs get this from validate_plugin.validate_manifest instead;
    # it is deliberately NOT emitted per-skill (that duplicated it N times).
    # skill_path is the skill DIRECTORY here (skills/<name>), so the plugin root
    # is two levels up. Outside a plugin, load_cpv_config returns {} → no warning.
    _removed_size_keys = removed_cpv_size_keys_present(load_cpv_config(skill_path.parent.parent))
    if _removed_size_keys:
        report.warning(
            "plugin.json cpv." + ", cpv.".join(_removed_size_keys) + " no longer "
            "supported — skill size limits are token-based and non-negotiable "
            "(TRDD-021250b5).",
            "SKILL.md",
        )

    if args.json:
        print_json(report)
    elif args.report:
        save_report_and_print_summary(
            report,
            Path(args.report),
            "Comprehensive Skill Validation",
            print_results,
            args.verbose,
            plugin_path=args.skill_path,
        )
    else:
        print_results(report, args.verbose)

    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
