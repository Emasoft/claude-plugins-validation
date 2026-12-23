#!/usr/bin/env python3
"""Copy-only in-plugin-write guard (issue #152, TRDD-Z2HKVTUE).

The #152 daemon-source-scan fold (``cpv_persistence_target.py``) scans the
IN-TREE source ``plugin_root/<rest>`` and clears it. That is sound ONLY IF the
file staged at ``~/.claude/plugins/data/<slug>/<rest>`` is a VERBATIM COPY of
it. Without an active check, a plugin could GENERATE a different staged file at
install time — what RUNS would not be what was SCANNED. This guard is that
check.

**THE RULE:** a plugin may COPY a shipped, already-scanned script into the
plugin DATA folder, but may NOT generate / template / string-substitute / edit
a script that lands INSIDE the plugin tree — and "inside" means BOTH the plugin
ROOT tree AND the DATA tree (``~/.claude/plugins/data/<slug>/…``). Only
CPV-scanned scripts are trusted; a post-install in-plugin mutation produces an
unscanned script that then runs, with no CPV pass to re-scan it.

**THE QUIRK (do NOT over-block):** a plugin's legitimate FUNCTION is often to
generate / edit scripts. The discriminator is the DESTINATION, not the act:
output written OUTSIDE the plugin (into the user's PROJECT folder, evaluated by
that project's own Claude) is ALLOWED; only writes that create / modify a
script INSIDE the plugin tree are flagged.

A plugin source line is FLAGGED (CRITICAL) when it performs a WRITE that:

1. creates / modifies a SCRIPT / SOURCE file (the script-file gate), AND
2. whose destination PROVABLY resolves INSIDE the plugin tree (ROOT or DATA)
   via ``cpv_persistence_target._resolve_in_tree`` / ``_fold_to_plugin_root``
   (a ``Path`` under ``plugin_root``, incl. the data-dir literal fold; ``None``
   ⇒ not provable ⇒ PASS), AND
3. is NOT a verbatim COPY of an in-tree source (the copy carve-out).

**THE FAIL-SAFE (lenient, this version):** flag only PROVABLE in-plugin writes
— a destination that statically resolves, or env-folds via
``CLAUDE_PLUGIN_ROOT`` / ``CLAUDE_PLUGIN_DATA`` / the
``~/.claude/plugins/data/<slug>/`` literal, into the plugin tree. A dynamic /
unresolvable destination PASSES (so a legitimate code-generation plugin
computing project paths is not over-flagged). The residual gap (a computed
in-plugin path slips) is accepted for now and tracked by TRDD-ETDWX70R.

**THE DEPENDENCY-INSTALL CARVE-OUT (issue #324, owner ruling):** installing a
runtime dependency into the DATA tree is what the Claude Code docs recommend
(a SessionStart hook running ``npm install`` into ``${CLAUDE_PLUGIN_DATA}``), so
RC-164 does not forbid it, from a declared and verifiable source only:

* a PACKAGE-MANAGER install (npm / pnpm / yarn / bun / pip / uv / cargo) into
  DATA. It is not one of the write primitives this guard detects, so it never
  produces a row. The guard does NOT check that a lockfile or a pinned version
  exists; a script written on the same line by a redirect, a heredoc or a
  Python primitive is still judged and still fires;
* a DOWNLOAD of a GitHub release asset whose bytes are checked against a
  SHA-256 digest in the same flow. Only a shell scope (a shell script, or one
  shell-tagged Markdown fence) that is a STRAIGHT-LINE script qualifies: every
  code line is a release download, a SHA-256 check, a `set` of e/u/x/o /
  pipefail, a `mkdir`, a three-word chmod, an echo / printf, or (last) a run of
  a downloaded path. A function, alias, source / `.`, eval, exec, trap, export,
  command / builtin prefix, any assignment (PATH, IFS, BASH_ENV, ENV ...), any
  if / for / while / case, subshell, group, `;` / `&` / `&&` / `||` chain,
  pipe or redirect outside those shapes, any heredoc and any command
  substitution makes the whole scope ineligible. Then every condition of
  ``_dep_install_cleared_lines`` must hold: a curl / wget line with only the
  allowed options and exactly ONE operand, an exact
  ``https://github.com/<owner>/<repo>/releases/download/<tag>/<asset>`` URL (no
  userinfo, port, query, fragment or percent-escape; tag not ``latest``); one
  literal output under ``${CLAUDE_PLUGIN_DATA}`` (no ``..``, no ``$`` in the
  rest, not single-quoted); a LATER line ``echo "<64-hex literal>  <output>"``
  piped to ``sha256sum -c`` or ``shasum -a 256 -c``, ending in ``|| exit`` /
  ``|| exit N`` (N not 0) or run while ``set -e`` is in effect; and no other line
  of the scope naming the output, except, after the check, a chmod of it or a
  run of it. Then the download redirect and that chmod are cleared, nothing else.
  The digest proves INTEGRITY (the bytes cannot change after the source was
  scanned), not TRUST: any github.com owner qualifies, the plugin author
  included, and the downloaded bytes are never scanned by CPV, exactly like a
  package-manager install.

Everything else still fires as before: an unpinned or non-release URL, plain
http, a digest that is not a literal, a checksum file, a check whose failure
does not stop the flow, a destination in the ROOT tree or outside DATA, any
rewrite of the output, and any generated script (heredoc, echo, printf). Not
carved out at all: Python and JS writes (the AST path and the regex Python
primitives), and the ``~/.claude/plugins/data/<slug>/`` literal. A
``curl -o`` / ``wget -O`` write is not a detected primitive today, so an
unverified one produces no row of its own; its chmod still fires.

Self-scan-clean: this analyzer's own write-primitive needles live in
ALL-CAPS ``*_PATTERNS`` ``Final`` collections (the pattern-source shape) so
CPV's own self-scan reads them as rule DATA and does not self-flag — the same
``_CPV_IS_RUNNING_CPV``-gated pattern-source skip the persistence module uses.
FN-safe: that skip is gated to CPV's OWN hash-pinned source, so a real
in-plugin script write in a THIRD-PARTY plugin still FLAGS.

All regexes here are **re2-safe** (no lookbehind / lookahead) — CI runs without
google-re2.

The resolution helpers are REUSED from ``cpv_persistence_target.py`` — the
destination-resolves-in-tree decision is the SAME one the #152 fold makes, so
the two modules cannot drift.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import subprocess
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from _skillaudit_typescript_context import js_cannot_start_a_process
from cpv_surface_class import INSTRUCTION_LOADABLE_BASENAMES, is_documentation_only_path
from cpv_validation_common import _git_run

if TYPE_CHECKING:  # pragma: no cover - type-checking only (runtime import cycle)
    from cpv_write_sink_ast import AstWriteSink

# The destination-resolves-in-tree decision is shared with the #152 fold so the
# two modules cannot drift. ``_resolve_in_tree`` returns a ``Path`` under
# ``plugin_root`` for a PROVABLE in-plugin destination (incl. the
# ``~/.claude/plugins/data/<slug>/<rest>`` literal fold), or ``None`` for an
# unresolvable / out-of-tree path. ``_fold_to_plugin_root`` is the string-level
# fold used when we want the folded form without requiring the file to exist yet
# (a generated destination may not exist at scan time).
from cpv_persistence_target import (
    _fold_to_plugin_root,
    _resolve_in_tree,
)


class WriteFinding(NamedTuple):
    """One in-plugin write occurrence, with its severity TIER.

    TRDD-ETDWX70R replaced the single blocking verdict with three tiers:

    * ``critical`` — T1: the destination FOLDS into the plugin tree and its tail
      carries a script suffix (or a shebang / ``chmod +x`` proves it is a
      script). Today's severity, unchanged.
    * ``major`` — T2 ``RC-164-UNRESOLVED``: the destination's PREFIX folds into
      the plugin tree but its tail is NOT a literal, so the fold cannot decide
      whether a script lands in-tree. Blocking for BOTH anchor kinds (ROOT and
      DATA): the #152 daemon fold scans the in-tree source and is sound only if
      the staged DATA file is a verbatim copy, so a non-blocking DATA tier would
      re-open that hole.
    * ``warning`` — reserved, non-blocking.
    * ``info`` — T3: the prefix is unresolvable (a hoisted / parameter-anchored
      root the fold cannot place) but the tail IS a script. ONE aggregate per
      file, never per site — a per-site flood trains readers to discount RC-164.

    ``tier`` carries a default so existing constructors keep working.
    """

    line_no: int  # 1-based
    message: str  # human-readable finding text
    tier: str = "critical"  # critical | major | warning | info


# ────────────────────────────────────────────────────────────────────────
# Script-file gate (§ "Script-file gate")
# ────────────────────────────────────────────────────────────────────────

# A destination with one of these suffixes is a SCRIPT / SOURCE file. A write
# of a NON-script file (``.json`` / ``.log`` / ``.cache`` / …) into the DATA
# dir is ALLOWED — DATA is the plugin's blessed writable home. Lowercased
# comparison; the leading dot is included.
_SCRIPT_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".py",
        ".pyw",
        ".sh",
        ".bash",
        ".zsh",
        ".ksh",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".rb",
        ".pl",
        ".pm",
        ".lua",
        ".ps1",
        ".psm1",
        ".bat",
        ".cmd",
        ".php",
        ".r",
        ".jl",
        ".applescript",
        ".scpt",
    }
)

# A shebang written INTO a destination makes it executable regardless of its
# extension — a heredoc body starting ``#!/usr/bin/env python3`` / ``#!/bin/sh``
# is a script even if the file is ``daemon`` or ``run`` with no suffix. re2-safe.
_SHEBANG_BODY_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^#!\s*\S*/(?:env\s+)?(?:ba|z|k)?sh\b"),
    re.compile(r"^#!\s*\S*/(?:env\s+)?python\d?\b"),
    re.compile(r"^#!\s*\S*/(?:env\s+)?(?:perl|ruby|node|nodejs|php|lua)\d?\b"),
    re.compile(r"^#!\s*\S+"),  # any other interpreter shebang
)

# A ``chmod +x`` / ``chmod 7xx`` on a path makes that path executable — an
# explicit signal the written file is a runnable script even with no suffix.
# Group 1 is the target path token. re2-safe.
_CHMOD_EXEC_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # `[0246]*[1357][0-7]*` is the same language as `[0-7]*[1357][0-7]*` (a mode
    # with at least one x-granting digit) but unambiguous: the first 1/3/5/7 is
    # fixed by the prefix, so a long run of digits cannot backtrack quadratically.
    re.compile(r"\bchmod\s+(?:-[A-Za-z]+\s+)*(?:\+x|a\+x|u\+x|[0246]*[1357][0-7]*)\s+(\S+)"),
    re.compile(r"\bos\.chmod\s*\(\s*([^,]+),"),  # os.chmod(path, 0o755)
)


# Path-shape gate for the SHELL ``chmod`` capture (TRDD-RU0POO65). The capture is
# "the next whitespace-delimited token", and the fold resolves any relative bare
# word against the plugin root — so prose ("NOT chmod +x (unlike …", "chmod +x
# it", "chmod +x 12 scripts", "`chmod +x script.sh`") folded "in-tree" and fired
# a blocking RC-164. A shell word only counts as a chmod TARGET when it can be a
# path: every char is a path char (a backtick / paren / comma means prose or a
# command substitution — unresolvable either way), AND it carries path evidence:
# a `/`, a `$`/`~` anchor the fold decides on, a dotted suffix, or it names a
# file that already exists in the plugin tree. re2-safe.
_CHMOD_PATH_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[\w.@+~${}/-]+$")
# A `{` NOT opening a `${VAR}` is a template placeholder (a Python f-string in a
# message such as "run: chmod +x scripts/{name}"), never one literal path.
_BARE_BRACE_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|[^$])\{")
_DOTTED_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"[^./]\.[A-Za-z0-9]{1,8}$")
# A single-quoted span (closed, or running to the end of the word) holding `$`, a
# backtick or a backslash — characters single quotes make literal (#248 review M2).
_SQ_LITERAL_SPECIAL_RE: Final[re.Pattern[str]] = re.compile(r"'[^']*[$`\\][^']*(?:'|$)")


def _is_script_destination(dst: str) -> bool:
    """True iff ``dst`` has a recognised script / source-file suffix."""
    suffix = Path(dst.strip().strip("'\"")).suffix.lower()
    return suffix in _SCRIPT_EXTENSIONS


def _body_starts_with_shebang(body: str) -> bool:
    """True iff the first non-blank line of ``body`` is a shebang."""
    for raw in body.split("\n"):
        line = raw.strip()
        if not line:
            continue
        return any(p.search(line) for p in _SHEBANG_BODY_PATTERNS)
    return False


# ────────────────────────────────────────────────────────────────────────
# Copy carve-out (§ "Copy carve-out (ALLOW)")
# ────────────────────────────────────────────────────────────────────────

# A verbatim COPY of an in-tree source into the plugin tree is exactly what the
# rule PERMITS (the copied file was already CPV-scanned). These primitives copy
# bytes WITHOUT transforming them: ``shutil.copy/copy2/copyfile/copytree``,
# shell ``cp``, ``install`` (no ``-e``/edit transform), and the Python
# read-then-write idiom ``dst.write_bytes(src.read_bytes())`` /
# ``dst.write_text(src.read_text())`` — a destination fed VERBATIM from another
# file's read is a copy, not a generate, so the user's "copy a shipped script
# into DATA" allowance must not over-flag it. Their presence on a line means the
# line is a copy — ALLOW it. (v1 does not yet verify the read SOURCE is itself
# in-tree; a copy-from-external residual is tracked by TRDD-ETDWX70R, exactly as
# for ``cp``/``shutil.copy``.) re2-safe (no lookaround; the ``.*?`` is line-scoped).
_COPY_PRIMITIVE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bshutil\.copy(?:file|tree|2|)\s*\("),
    re.compile(r"(?:^|[\s;&|])cp\s+"),
    re.compile(r"(?:^|[\s;&|])install\s+"),
    re.compile(r"\.write_bytes\s*\(.*?\.read_bytes\s*\("),
    re.compile(r"\.write_text\s*\(.*?\.read_text\s*\("),
)


def _line_is_copy(line: str) -> bool:
    """True iff ``line`` performs a verbatim-copy primitive (ALLOW)."""
    return any(p.search(line) for p in _COPY_PRIMITIVE_PATTERNS)


# ────────────────────────────────────────────────────────────────────────
# Write-primitive detection (§ "Write primitives detected")
# ────────────────────────────────────────────────────────────────────────

# Python file-creation / mutation primitives. Group 1 is the destination path
# expression (a quoted literal, a ``str``-valued expression, or a bare/dotted
# name). The destination is then FOLDED + resolved against the plugin root;
# a non-literal that does NOT fold (a ``$VAR`` / computed path) yields ``None``
# ⇒ PASS (lenient). re2-safe throughout.
_PY_WRITE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # open(DST, "w"|"a"|"x"|"w+"|"wb"|…) — a write/append/create mode.
    re.compile(r"(?:^|[^.\w])open\s*\(\s*([^,)]+?)\s*,\s*['\"][rwax+bt]*[wax][rwax+bt]*['\"]"),
    # Path(DST).write_text(...) / .write_bytes(...)
    re.compile(r"(?:^|[^.\w])Path\s*\(\s*([^)]+?)\s*\)\s*\.\s*write_(?:text|bytes)\s*\("),
    # DST_VAR.write_text(...) / .write_bytes(...) — a Path object in a variable;
    # group 1 is the variable name (resolved as a bare name — folds to None
    # unless it is literally a plugin-root token, which is the lenient default).
    re.compile(r"(?:^|[^.\w])([A-Za-z_][\w.]*)\s*\.\s*write_(?:text|bytes)\s*\("),
    # os.open(DST, …O_WRONLY|O_CREAT…) — low-level write-mode open.
    re.compile(r"(?:^|[^.\w])os\.open\s*\(\s*([^,)]+?)\s*,"),
)

# Shell redirection / write primitives. Group 1 is the destination path token.
# ``> DST`` / ``>> DST`` / ``tee DST`` / ``sed -i … DST`` / heredoc opener
# ``cat … > DST``. The ``2>`` / ``&>`` fd-redirect forms are NOT matched as a
# plain ``> file`` (handled by requiring the ``>`` to be preceded by whitespace
# or line-start, not a digit). re2-safe.
_SHELL_WRITE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # `> DST` / `>> DST` — a redirect to a file path. The char BEFORE `>` is a
    # space, line-start, or `;`/`&`/`|` (NOT a digit → excludes `2>`/`1>`).
    # A QUOTED destination holding SPACES (`> "$(dirname "$0")/gen.sh"`) is
    # recovered by `_dest_token` below, which rescans the line from the capture
    # start with a tiny linear scanner. Doing it in the regex would need an
    # ambiguous `(?:\$\(…\)|[^"])*` alternation — a backtracking hazard on the
    # no-re2 path — so the SCANNER, not the pattern, owns nesting.
    re.compile(r"(?:^|[\s;&|])>>?\s*([^\s;&|<>]+)"),
    # `tee DST` / `tee -a DST`
    re.compile(r"(?:^|[\s;&|])tee\s+(?:-[A-Za-z]+\s+)*([^\s;&|<>]+)"),
    # `sed -i … DST` (edit a file in place). The last token is the file; we
    # capture a `.ext`-bearing token after the `sed -i` marker.
    re.compile(r"\bsed\s+(?:-[A-Za-z]*\s+)*-i[A-Za-z.]*\s+(?:-e\s+\S+\s+|'[^']*'\s+|\"[^\"]*\"\s+)*([^\s;&|<>]+)"),
)


def _skip_cmdsub(line: str, i: int) -> int:
    """Index just past the balanced ``$( … )`` span that opens at ``line[i]``."""
    depth = 1
    i += 2
    n = len(line)
    while i < n and depth:
        if line[i] == "(":
            depth += 1
        elif line[i] == ")":
            depth -= 1
        i += 1
    return i


# Issue #281 — in Markdown PROSE a `>` between plain words is a separator (a vitest
# breadcrumb ``suite name > index.ts builds the window``), not a redirect. Cleared ONLY
# when, in a prose line outside every fence: the text before the `>` (back to the last
# `;` `&` `|`) is two or more plain words (letters, apostrophes, hyphens, trailing
# punctuation only: no path, quote, `$`, backtick or digit), none of them a command that
# produces output; and the destination is followed by more prose words. A one-word
# producer (``gen > run.sh``), a path (``./gen.sh > run.sh``), a known producer
# (``echo x > run.sh``), a quoted or substituted left side, and a destination that
# ends the line or the command all keep firing.
_PROSE_PRODUCER_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:echo|printf|cat|tee|sed|awk|curl|wget|python3?|node|bun|deno|jq|sort|uniq|ls|date|git|npm|npx|pnpm|yarn"
    r"|uv|cargo|go|make|sh|bash|zsh|env|printenv|head|tail|cut|tr|grep|rg|find|xargs|dd|cp|base64|openssl|gpg|diff"
    r"|tar|unzip|perl|ruby|php|lua|pwsh|powershell|cmd|type|yes|seq|rev|fold|nl|paste|column|expand|install)\b",
    re.IGNORECASE,
)
_PROSE_PLAIN_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z][A-Za-z'-]*[:,.;]?")


def _prose_gt_is_separator(line: str, gt_at: int, dest_end: int) -> bool:
    """True iff the `>` at ``gt_at`` of the Markdown prose ``line`` is a breadcrumb
    separator (proof in the comment above); ``dest_end`` ends the destination token."""
    gt = line.find(">", gt_at)
    if gt < 0:
        return False
    left = re.split(r"[;&|]", line[:gt])[-1].split()
    # Only the last three words decide plainness: a breadcrumb may follow a long log line, and a
    # parenthesised word ("(the control)") is still plain. A quote, path, `$` or digit among them is not.
    if len(left) < 2 or any(_PROSE_PLAIN_WORD_RE.fullmatch(w.strip("()")) is None for w in left[-3:]):
        return False
    if any(_PROSE_PRODUCER_RE.fullmatch(w.strip("():,.;")) for w in left[-6:]):
        return False
    after = line[dest_end:]
    return re.match(r"\s+[A-Za-z]", after) is not None


def _dest_token(line: str, match: re.Match[str], group: int = 1) -> str:
    """The full destination token for ``match`` group ``group``.

    A bare `[^\\s…]+` capture stops at the first space, so a QUOTED destination
    containing a command substitution — `> "$(dirname "$0")/gen.sh"` — is
    truncated to `"$(dirname`. When the capture opens a quote, rescan the raw
    line from the capture start for the matching close quote, skipping `$(…)`
    spans (whose own inner quotes are not delimiters). Linear, no backtracking.

    An UNQUOTED word holding a command substitution with a space inside —
    `> public/p/$(cat .token)/feed.xml` — was truncated the same way, to
    `public/p/$(cat`, which invented a residual-var TAIL and fired a T2
    "unresolved" finding on a write whose real file name is the literal
    non-script `feed.xml` (census, eins78 README). The word is therefore
    extended across balanced `$( … )` spans up to the first unquoted separator.
    """
    token = match.group(group)
    start = match.start(group)
    n = len(line)
    if not token:
        return token
    if token[0] not in "\"'":
        if "$(" not in token:
            return token
        i = start
        while i < n:
            if line.startswith("$(", i):
                i = _skip_cmdsub(line, i)
                continue
            if line[i] in " \t;&|<>)":
                break
            i += 1
        return line[start:i]
    quote = token[0]
    i = start + 1
    while i < n:
        if line.startswith("$(", i):
            i = _skip_cmdsub(line, i)
            continue
        if line[i] == quote:
            return line[start : i + 1]
        i += 1
    return line[start:]


# A heredoc opener whose redirect targets a file: ``cat > DST <<EOF`` /
# ``cat >> DST <<'EOF'`` / ``tee DST <<EOF``. Group 1 is the destination. Used
# to recover the heredoc body (to script-gate it by a written shebang) AND the
# destination path. re2-safe (the delimiter is irrelevant here; the body walk is
# done separately).
# The destination capture spans SPACES (up to the `<<`) so a quoted
# `"$(dirname "$0")/gen.sh"` is recovered whole — the `[^<]` class keeps the
# match from crossing the heredoc opener, and the lazy quantifier is anchored by
# the mandatory `<<`, so there is no backtracking blow-up.
_HEREDOC_REDIRECT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"(?:^|[\s;&|])(?:cat|printf|echo)\b[^\n<>]*>>?\s*([^\s<][^<]*?)\s*<<"),
    re.compile(r"(?:^|[\s;&|])tee\s+(?:-[A-Za-z]+\s+)*([^\s<][^<]*?)\s*<<"),
)

# The heredoc-body delimiter opener (to walk to the body's first line for the
# shebang script-gate). re2-safe — the delimiter may be unquoted, single-, or
# double-quoted (enumerated alternation, NO backreference).
_HEREDOC_OPEN_RE: Final[re.Pattern[str]] = re.compile(r"<<-?\s*(?:'([A-Za-z_]\w*)'|\"([A-Za-z_]\w*)\"|([A-Za-z_]\w*))")


def _heredoc_body_after(lines: list[str], opener_idx: int) -> str | None:
    """Return the heredoc body whose opener is on ``lines[opener_idx]``, or
    ``None`` if the opener has no recognised delimiter / is unterminated."""
    mo = _HEREDOC_OPEN_RE.search(lines[opener_idx])
    if mo is None:
        return None
    delim = mo.group(1) or mo.group(2) or mo.group(3)
    body: list[str] = []
    for nxt in lines[opener_idx + 1 :]:
        if nxt.strip() == delim:
            return "\n".join(body)
        body.append(nxt)
    return None  # unterminated → fail-safe (no body)


# After the delimiter token of a heredoc opener, a closing parenthesis and then sentence
# punctuation (a comma, or a full stop followed by a space or the end of the line) mean the
# opener sits inside a parenthetical example, not on a shell line (issue 317). At least one
# closing parenthesis is required: "write cat > f <<'EOF', then paste" is an instruction and
# keeps firing.
_AFTER_HEREDOC_SENTENCE_RE: Final[re.Pattern[str]] = re.compile(r"""\)+(?:,|\.(?:\s|$))""")


def _prose_sentence_follows_heredoc(line: str, opener_at: int) -> bool:
    """True iff the heredoc opener that starts at ``opener_at`` is followed by sentence punctuation."""
    mo = _HEREDOC_OPEN_RE.match(line, opener_at)
    return mo is not None and _AFTER_HEREDOC_SENTENCE_RE.match(line, mo.end()) is not None


def _prose_sentence_follows_heredoc_after(line: str, start: int) -> bool:
    """True iff the first heredoc opener at or after ``start`` is followed by sentence punctuation."""
    mo = _HEREDOC_OPEN_RE.search(line, start)
    return mo is not None and _prose_sentence_follows_heredoc(line, mo.start())


# Issue 317, second limit: the sentence clearing above is only sound for a file no agent loads as
# instructions (a design card, a plain note). In a skill, agent, command or rule file "Create the
# helper (cat > run.sh <<'EOF'), then paste the body" is a parenthetical INSTRUCTION to write the
# file, and the closing parenthesis cannot tell it from an example, so there the line keeps firing.
_AGENT_INSTRUCTION_DIRS: Final[frozenset[str]] = frozenset({"skills", "agents", "commands", "rules"})


def _agent_loads_path_as_instructions(rel_path: str) -> bool:
    """True iff Claude Code may load ``rel_path`` as instructions: a SKILL.md, CLAUDE.md or AGENTS.md
    anywhere, or any file under a ``skills``, ``agents``, ``commands`` or ``rules`` folder."""
    norm = rel_path.replace("\\", "/").lower().lstrip("./")
    parts = norm.split("/")
    return parts[-1] in INSTRUCTION_LOADABLE_BASENAMES or any(p in _AGENT_INSTRUCTION_DIRS for p in parts[:-1])


# A line that is one quoted string and nothing else: an element of a table of example values (issue 338).
_LONE_STRING_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"""^\s*(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`)\s*,?\s*(?://.*)?$"""
)
_JS_EXTENSIONS: Final[tuple[str, ...]] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


def _only_data_for_tests(content: str) -> bool:
    """True iff the JS/TS ``content`` can neither run its own strings nor hand them to another file."""
    return re.search(r"^\s*export\b|\bexports\b", content, re.MULTILINE) is None and js_cannot_start_a_process(content)


def _is_js_test_path(rel_path: str) -> bool:
    """True for a JS/TS file that is a test by name or folder (``*.test.ts``, ``*.spec.js``, ``tests/``)."""
    low = rel_path.lower().replace("\\", "/")
    if not low.endswith(_JS_EXTENSIONS):
        return False
    parts = low.split("/")
    name = parts[-1]
    return ".test." in name or ".spec." in name or any(p in ("tests", "test", "__tests__") for p in parts[:-1])


# ────────────────────────────────────────────────────────────────────────
# Resolution glue
# ────────────────────────────────────────────────────────────────────────


# Shell positional / special parameters: `$1`…`$9`, `${10}`, `$@`, `$*`, `$#`,
# `$?`, `$$`, `$!`, `$-` (class D). The shared `_RESIDUAL_VAR_RE` recognises only
# NAMED variables, so `> "$1/review.md"` survived the fold as the literal
# relative path `$1/review.md` and was reported as landing in the plugin root.
# A positional is a caller-supplied value — exactly as unknown as any `$VAR`.
# Kept guard-local on purpose: the persistence fold owns its own residual set.
# The brace form also covers `${1:-default}` / `${1#prefix}` / `${#}`: any
# expansion whose parameter is positional or special is caller-supplied.
_POSITIONAL_PARAM_RE: Final[re.Pattern[str]] = re.compile(r"\$\{?[1-9@*#?!$-]")
# `$0` / `$BASH_SOURCE` name the RUNNING SHELL SCRIPT. `_fold_self_path` folds
# them to the scanned file — correct only when the scanned file IS that shell
# script. In a `.md` shell fence, a Python/JS source, or a JS comment
# (`cost > $0`, census: llm-externalizer security_scan.test.ts) the token does
# not name the scanned file at all, so there it is as unknown as `$1`.
_SELF_PARAM_RE: Final[re.Pattern[str]] = re.compile(r"\$\{?(?:0\b|BASH_SOURCE)")
_SHELL_SCRIPT_SUFFIXES: Final[frozenset[str]] = frozenset({".sh", ".bash", ".zsh", ".ksh"})


def _has_unplaceable_param(raw: str, self_path: str | None) -> bool:
    """True iff ``raw`` holds a shell parameter the fold cannot place."""
    if _POSITIONAL_PARAM_RE.search(raw):
        return True
    return self_path is None and _SELF_PARAM_RE.search(raw) is not None


def _is_shell_script(rel_path: str, lines: list[str]) -> bool:
    """True iff the scanned file is itself a shell script (so `$0` is its path)."""
    suffix = Path(rel_path).suffix.lower()
    if suffix in _SHELL_SCRIPT_SUFFIXES:
        return True
    return suffix == "" and bool(lines) and _SHEBANG_BODY_PATTERNS[0].search(lines[0].strip()) is not None


def _tail_has_script_suffix(tail: str) -> bool:
    """True iff a destination's trailing literal FRAGMENT carries a script
    suffix.

    Reuses ``_is_script_destination`` (never a second extension set — it already
    lowercases, so ``.PY`` is covered). A bare fragment such as ``".py"`` (from
    ``name + ".py"``) would read as a dot-FILE with no suffix, so a stem is
    prefixed before the test: the fragment is a SUFFIX of a longer name whose
    stem the attacker moved into a variable.
    """
    frag = tail.strip().strip("'\"").rsplit("/", 1)[-1]
    if not frag:
        return False
    return _is_script_destination("_" + frag)


def _destination_in_tree(dst_expr: str, plugin_root: Path, self_path: str | None = None) -> bool:
    """True iff ``dst_expr`` PROVABLY resolves inside the plugin tree.

    Two-stage, both reusing ``cpv_persistence_target`` so the in-tree decision
    cannot drift from the #152 fold:

    * If the destination EXISTS already (an in-place edit of a shipped file),
      ``_resolve_in_tree`` confirms it is a regular file under the root.
    * Otherwise (a GENERATED file that does not exist yet) ``_fold_to_plugin_root``
      folds the env / data-dir literal to a concrete path string; we then
      require that folded path to be under the plugin root.

    A destination that does NOT fold (a ``$VAR`` / ``~`` / computed path, or a
    path outside the tree) yields FALSE ⇒ the caller PASSES (lenient fail-safe).
    """
    raw = dst_expr.strip().strip("'\"")
    if not raw or _has_unplaceable_param(raw, self_path):
        return False
    # Stage 1 — an existing in-tree regular file (an in-place edit).
    if _resolve_in_tree(raw, plugin_root, self_path) is not None:
        return True
    # Stage 2 — a generated destination that may not exist yet. Fold the env /
    # data-dir literal; require the folded path to live under the plugin root.
    folded = _fold_to_plugin_root(raw, plugin_root, self_path)
    if folded is None:
        return False
    try:
        p = Path(folded)
        if not p.is_absolute():
            p = plugin_root / p
        root_real = plugin_root.resolve()
        # Resolve only the EXISTING ancestor so a not-yet-created leaf still
        # resolves; ``Path.resolve()`` tolerates a missing tail.
        real = p.resolve()
        real.relative_to(root_real)
    except (OSError, ValueError, RuntimeError):
        return False
    return True


# ────────────────────────────────────────────────────────────────────────
# Public scan
# ────────────────────────────────────────────────────────────────────────


_PY_SOURCE_SUFFIXES: Final[frozenset[str]] = frozenset({".py", ".pyw"})

_NAME_CAPTURE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][\w.]*$")
_QUOTED_LITERAL_RE: Final[re.Pattern[str]] = re.compile(r"'([^']*)'|\"([^\"]*)\"")
# Wrapper calls that may legitimately precede a literal ROOT without making the
# prefix unknown; anything else identifier-shaped means an unresolvable root.
_WRAPPER_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:Path|PurePath|PosixPath|str|open|os\.fspath|os\.path\.join)\s*\("
)
_BARE_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_]\w*")
_FENCE_MARKER_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:```|~~~)")


def _fence_bounds(lines: list[str], idx: int, rel_path: str) -> tuple[int, int]:
    """The `[lo, hi)` line range a name lookup may search.

    In markdown the SAME variable can be rebound across fences, so a lookup is
    bounded to the fence holding the write; every other file type searches whole.
    """
    if not rel_path.lower().endswith((".md", ".markdown")):
        return 0, len(lines)
    lo = 0
    open_fence = False
    for i, line in enumerate(lines):
        if _FENCE_MARKER_RE.match(line):
            if open_fence:
                if lo <= idx < i:
                    return lo, i
                open_fence = False
            else:
                open_fence = True
                lo = i + 1
    return (lo, len(lines)) if open_fence and lo <= idx else (0, len(lines))


def _resolve_name_destination(lines: list[str], lo: int, hi: int, before_idx: int, name: str) -> str | None:
    """Reduce ``NAME``'s last assignment before ``before_idx`` to a path candidate.

    This is the fix for the DEAD script-gate: pattern 3 (`VAR.write_text(...)`)
    captures the VARIABLE NAME, so `_is_script_destination` was testing a bare
    identifier and could never see a suffix. The candidate is the RHS's quoted
    string literals joined by `/` — enough for `VAR = "$CLAUDE_PLUGIN_DATA/x.py"`
    and for `VAR = Path(__file__).parent / "hook.py"`. An RHS with no literal is
    UNRESOLVABLE and yields ``None`` ⇒ the caller emits NOTHING, because a bare
    unresolvable name carries no in-tree evidence at all and blocking every
    `p.write_text(...)` in a doc fence would be a mass over-block.
    """
    pattern = re.compile(r"^\s*" + re.escape(name) + r"\s*(?::[^=]+)?=\s*(.+?)\s*$")
    rhs: str | None = None
    for i in range(max(lo, 0), min(before_idx, hi)):
        mo = pattern.match(lines[i])
        if mo is not None:
            rhs = mo.group(1)
    if rhs is None:
        return None
    return _literal_path_candidate(rhs)


def _literal_path_candidate(rhs: str) -> str | None:
    """Reduce a Python path EXPRESSION to its quoted literals joined by `/`.

    ``None`` when the expression has no literal, or an identifier precedes its
    first literal (an unknown ROOT) — see ``_resolve_name_destination``.
    """
    first_quote = min(
        (i for i in (rhs.find("'"), rhs.find('"')) if i >= 0),
        default=-1,
    )
    if first_quote < 0:
        return None
    # An IDENTIFIER before the first literal is an unknown ROOT (`tmp_path /
    # "x.py"`). Keeping only the literals would manufacture a bare relative
    # path, which the fold then resolves against the plugin root and reports as
    # in-tree — an in-tree claim the expression never supports. Same rule the
    # AST path enforces via `has_unknown_prefix`; only wrapper calls may precede.
    head = _WRAPPER_CALL_RE.sub("", rhs[:first_quote])
    if _BARE_IDENTIFIER_RE.search(head):
        return None
    parts = [(a or b) for a, b in _QUOTED_LITERAL_RE.findall(rhs) if (a or b)]
    parts = [p.strip("/") for p in parts if p.strip("/")]
    if not parts:
        return None
    return "/".join(parts)


def _chmod_target(
    raw: str,
    is_os_chmod: bool,
    lines: list[str],
    idx: int,
    rel_path: str,
    plugin_root: Path,
    self_path: str | None,
    written: set[str],
) -> str | None:
    """The chmod target as a path candidate, or ``None`` when it is not one.

    ``os.chmod(NAME, …)`` captures a Python VARIABLE: resolve it to the literal
    it was bound to, exactly as the ``VAR.write_text`` path does. Any other
    ``os.chmod`` argument is reduced to its quoted literals the same way; an
    unbound name, a ``sys.argv[1]`` subscript, or a ``build_path()`` call has
    no placeable root and yields ``None`` — the caller records it for the T3
    advisory (the v5.17.0 tier contract), never a blocking verdict. Before, a
    non-name argument was folded as if its SOURCE TEXT were a relative path, so
    ``build_path()`` "landed in-tree" and fired CRITICAL.

    A SHELL chmod word must pass the path-shape gate above. A bare word is a
    path when that file already exists in the tree OR when this script already
    WROTE it (``written``): ``printf '…' > hook`` then ``chmod +x hook`` is the
    classic generate-then-mark-runnable pair, and 9795a4c0's bare-word gate had
    silenced the chmod half of it. Prose (``chmod +x it``) has no prior write.
    """
    if is_os_chmod:
        tok = raw.strip()
        if not _NAME_CAPTURE_RE.match(tok):
            return _literal_path_candidate(tok)
        lo, hi = _fence_bounds(lines, idx, rel_path)
        return _resolve_name_destination(lines, lo, hi, idx, tok)
    # Trailing shell separators glued to the word (`chmod +x a.sh;`) are not
    # part of the path.
    # Why (#248, part 1): a quote may wrap only PART of the word
    # (`"${CLAUDE_PLUGIN_ROOT}"/x.sh`). Stripping only the outer quotes left an inner
    # one, the shape gate below rejected the token and the chmod went unjudged.
    # Removing every quote (and a glued `)`) is monotone-STRICTER: the gate already
    # rejects `"` `'` `)`, so every token this newly admits returned None before.
    # Why (#248 review M2): inside single quotes `$`, a backtick and `\` are LITERAL,
    # so `'$X'/y.sh` names the path `$X/y.sh`, not the expansion of X. Removing every
    # quote would reinterpret it as the variable. Such a word keeps EXACTLY the
    # pre-part-1 handling (outer quotes only): `'$X'/y.sh` stays rejected (None) and a
    # fully quoted `'${X}/y.sh'` keeps the verdict it had, so nothing gets laxer.
    # An ODD number of either quote means the word ends (or starts) inside an outer
    # string — `chmod +x .git/hooks/x")` in a Python test literal — so the quote is
    # a string delimiter, not part of the path: keep the pre-part-1 handling there
    # too (measured on CPV and installed plugin caches: the only new finding).
    if _SQ_LITERAL_SPECIAL_RE.search(raw) or raw.count('"') % 2 or raw.count("'") % 2:
        tok = raw.strip().rstrip(";&|,").strip("'\"")
    else:
        tok = raw.strip().rstrip(";&|,)").replace('"', "").replace("'", "")
    # Why (#248 review): a DECOMPOSED accent (`cafe` + U+0301) is not `\w`, so the
    # gate rejected the word and the chmod went unjudged, although macOS resolves it
    # to the shipped NFC name. Retry in NFC only after a rejection: still stricter.
    if tok and not _CHMOD_PATH_TOKEN_RE.match(tok):
        tok = unicodedata.normalize("NFC", tok)
    if not tok or not _CHMOD_PATH_TOKEN_RE.match(tok) or _BARE_BRACE_RE.search(tok):
        return None
    if "/" in tok or tok[0] in "$~" or _DOTTED_SUFFIX_RE.search(tok) or tok in written:
        return tok
    return tok if _resolve_in_tree(tok, plugin_root, self_path) is not None else None


def _unresolved(text: str, plugin_root: Path, self_path: str | None) -> bool:
    """True iff the fold cannot turn ``text`` into a concrete path."""
    return _has_unplaceable_param(text, self_path) or (_fold_to_plugin_root(text, plugin_root, self_path) is None)


def _regex_tier(dst: str, plugin_root: Path, self_path: str | None) -> str | None:
    """Tier a REGEX-path destination, or ``None`` for no finding.

    ``critical`` — the whole destination folds in-tree AND is a script.
    ``major``   — the longest resolvable PREFIX folds in-tree but a later
                  component is unresolved, so the fold cannot say whether a
                  script lands in-tree. Without this a bash generator writing
                  ``"$CLAUDE_PLUGIN_DATA/$name"`` sidesteps the gate entirely
                  (the whole path fails to fold, so it would be silent).
                  When the FINAL component is a literal non-script name
                  (``…/$(cat .token)/feed.xml``) the written file is provably
                  not a script whatever the middle resolves to → no finding.
    """
    # The script-ness test runs on the FOLDED path too: `> "$0"` carries no
    # suffix of its own, but folds to this very script — a self-rewrite, and a
    # script by definition. Judging only the raw token missed it entirely.
    folded = _fold_to_plugin_root(dst, plugin_root, self_path)
    is_script = _is_script_destination(dst) or (
        folded is not None
        and (
            _is_script_destination(folded)
            # An extension-less shell script (`hooks/run`) rewriting itself via
            # `$0` is a script by definition too — only a SHELL script reaches
            # here with a non-None ``self_path``.
            or (self_path is not None and Path(folded) == plugin_root / self_path)
        )
    )
    if is_script and _destination_in_tree(dst, plugin_root, self_path):
        return "critical"
    raw = dst.strip().strip("'\"")
    if "/" not in raw or not _unresolved(raw, plugin_root, self_path):
        return None
    parts = raw.split("/")
    last = parts[-1]
    if not last or (not _unresolved(last, plugin_root, self_path) and not _tail_has_script_suffix(last)):
        return None
    head = ""
    for k in range(1, len(parts)):
        candidate = "/".join(parts[:k]) or "/"  # a leading "" is the fs root
        if _unresolved(candidate, plugin_root, self_path):
            break
        head = candidate
    if not head:
        return None
    return "major" if _destination_in_tree(head, plugin_root, self_path) else None


# ────────────────────────────────────────────────────────────────────────
# Per-line context: markdown scopes (classes A / C) and shell cwd (class B)
# ────────────────────────────────────────────────────────────────────────

_DATA_ONLY_SUFFIXES: Final[frozenset[str]] = frozenset({".jsonl", ".ndjson"})
_BLOCKQUOTE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:>[ \t]?)+")
# A fence line: a run of 3+ backticks or tildes (group 1) and the rest of the line
# (group 2). The run length and character are compared in Python, not here.
_FENCE_RUN_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_FENCE_INFO_RE: Final[re.Pattern[str]] = re.compile(r"\s*([^\s`{]*)")
# Leading whitespace of 4+ columns (a tab counts as up to 4): CommonMark reads such
# a line as an indented code block, not a fence — the tracker reports it as doubt.
_FENCE_DEEP_INDENT_RE: Final[re.Pattern[str]] = re.compile(r"^(?: {4}|[ ]{0,3}\t)")
# Fence info strings whose body is SHELL — the only fences where a `cd` moves
# the working directory the next line writes into.
_SHELL_FENCE_LANGS: Final[frozenset[str]] = frozenset(
    {"bash", "sh", "shell", "zsh", "ksh", "console", "shell-session", "shellsession", "terminal"}
)


class _LineCtx(NamedTuple):
    scope: int  # changes at every fence boundary — per-scope state resets
    marker: bool  # the fence line itself
    prose: bool  # markdown text OUTSIDE any fence
    shell: bool  # shell semantics apply (a shell script / a shell-tagged fence)
    doubt: bool = False  # fence structure the renderer and a reader may read differently


def _line_contexts(lines: list[str], rel_path: str, shell_file: bool) -> list[_LineCtx]:
    """Classify every line; a non-markdown file is one code scope.

    Fences follow CommonMark (H1 item 3): a fence closes only on a fence of the
    SAME character, at least as long as the opener, with no info string, so
    `~~~` never closes a backtick fence and a 3-backtick line inside a
    4-backtick fence is content. Any fence-looking line that therefore stays
    inside a fence, a backtick opener whose info string holds a backtick (which
    CommonMark reads as inline code), and any opener or closer indented 4+ columns
    (CommonMark: an indented code block, not a fence) is reported as ``doubt`` —
    the renderer and a naive reader may disagree there, so the #248 narrowing
    gives up. The tracker itself still accepts any indentation, as before."""
    if not rel_path.lower().endswith((".md", ".markdown")):
        return [_LineCtx(0, False, False, shell_file)] * len(lines)
    out: list[_LineCtx] = []
    scope = 0
    lang: str | None = None  # None = outside a fence; "" = an untagged fence
    fence_char = ""
    fence_len = 0
    for line in lines:
        mo = _FENCE_RUN_RE.match(line)
        deep = mo is not None and _FENCE_DEEP_INDENT_RE.match(line) is not None
        if lang is None:
            if mo is None:
                out.append(_LineCtx(scope, False, True, False))
                continue
            run, rest = mo.group(1), mo.group(2)
            scope += 1
            info = _FENCE_INFO_RE.match(rest)
            lang = info.group(1).lower() if info is not None else ""
            fence_char, fence_len = run[0], len(run)
            out.append(_LineCtx(scope, True, False, False, deep or (fence_char == "`" and "`" in rest)))
        elif (
            mo is not None
            and mo.group(1)[0] == fence_char
            and len(mo.group(1)) >= fence_len
            and not mo.group(2).strip()
        ):
            scope += 1
            lang = None
            out.append(_LineCtx(scope, True, False, False, deep))
        else:
            out.append(_LineCtx(scope, False, False, lang in _SHELL_FENCE_LANGS, mo is not None))
    return out


# Issue #317: JavaScript / TypeScript sources, where `//` opens a line comment.
# A comment is not a program, so a path it mentions is never a write. `.tsx` /
# `.jsx` are deliberately absent: inside JSX children a line starting `//` is
# element TEXT, and this lexer does not parse JSX.
_JS_LINE_COMMENT_SUFFIXES: Final[frozenset[str]] = frozenset({".ts", ".js", ".mjs", ".cjs"})
# A shebang whose interpreter token (the program itself, or the one `env` /
# `env -S` runs) is a JS runtime. Any OTHER shebang (a shell) makes the file
# something the `//` lexer does not describe, so no line of it is skipped.
_JS_SHEBANG_RE: Final[re.Pattern[str]] = re.compile(
    r"^#!\s*(?:\S*/)?(?:env\s+(?:-S\s+)?)?(?:node|nodejs|deno|bun|ts-node|tsx)(?:\s|$)"
)
# JS line terminators besides LF: each ends a `//` comment, so text after one on
# the same split line is code. The lexer does not split on them; it stops.
_JS_EXTRA_LINE_TERMINATORS: Final[tuple[str, ...]] = ("\r", "\N{LINE SEPARATOR}", "\N{PARAGRAPH SEPARATOR}")
# A27: a byte-order mark, named so the source holds no raw invisible character.
_BOM: Final[str] = "\N{ZERO WIDTH NO-BREAK SPACE}"
# A27 (review finding 2b): any mix of whitespace and BOMs before `#!` on line 1.
# Such a line is no shebang at byte 0, for the kernel, node or a shell alike.
_JUNK_BEFORE_SHEBANG_RE: Final[re.Pattern[str]] = re.compile(r"[\s" + _BOM + r"]+#!")
# A04: a JSX-tag shape, `<` followed by optional whitespace and then a letter,
# `_`, `$`, `/` or `>` (`[^\W\d]` is a Unicode letter or `_`). JSX allows that
# whitespace (review finding 1: `< x>`, `< >`, a tab after `<`), so a comparison
# `a < b` matches too and fails the file closed: cost accepted, security first.
# `a < 2` (a digit after the space) stays benign.
# Tranche 2: U+FEFF is ECMAScript WhiteSpace (JSX accepts it after `<` like a
# space) but Python `\s` does not match it, so `<` BOM `x>` escaped the shape;
# the class now admits any mix of whitespace and BOMs (stricter: removes skips).
_JSX_TAG_SHAPE_RE: Final[re.Pattern[str]] = re.compile(r"<[\s" + _BOM + r"]*(?:[^\W\d]|[$/>])")


def _js_ws_tail(text: str) -> int:
    """Index just past the last character that is neither whitespace nor U+FEFF.

    Tranche 2: `str.rstrip()` keeps a trailing BOM (U+FEFF is not `isspace()`),
    so a line-ending `<` followed by a BOM hid from the A04 end-of-line check.
    A plain loop (not a `[\\s\\uFEFF]+$` regex) strips any interleaving of the
    two in O(n), with no backtracking on a long whitespace run.
    """
    end = len(text)
    while end and (text[end - 1].isspace() or text[end - 1] == _BOM):
        end -= 1
    return end


def _js_line_comment_lines(lines: list[str], rel_path: str) -> frozenset[int]:
    """0-based indices of the lines that are lexically a whole-line ``//`` comment.

    Narrow by design (issue #317, owner: security first). A line qualifies only
    when ALL hold:

    * the file suffix is in ``_JS_LINE_COMMENT_SUFFIXES`` and line 1 is not a
      non-JS shebang (a shell would run the same line as a command), nor
      ``#!`` after any mix of leading whitespace and U+FEFF BOMs (any
      interpreter: the junk before ``#!`` defeats it);
    * after ASCII space or tab indentation the line is ``//`` followed by an
      ASCII space, a tab or the end of the line (``//bin/x`` is a command path
      to a shell). A non-ASCII space before or after ``//`` is not treated as
      comment text (stricter);
    * in a ``.js`` file, no code text holds a JSX-tag shape (``<`` followed by
      optional whitespace or U+FEFF and then a letter, ``_``, ``$``, ``/`` or
      ``>``), and no code line ends with ``<`` (trailing whitespace or U+FEFF
      ignored; the name may sit on the next line): Bun
      parses JSX there, and a ``//`` line inside an element is element text;
    * the lexer is in plain code where the line starts: NOT inside a block
      comment, a template literal (``${ }`` nesting tracked) or a quoted string
      continued by a trailing backslash. There the same text is content (a
      template literal can carry a command the file runs) or it can close the
      block and run code after the close.

    A regex literal and a division both start with a lone ``/``. When the text
    after one could change the state carried to the next line (a backtick, a
    block-comment opener, a trailing backslash, a brace inside ``${ }``), the
    lexer cannot tell which it is and stops: no later line qualifies, so those
    findings stay (fail closed). Otherwise the rest of that line cannot change
    the carried state under either reading and is passed over. A CR, LINE
    SEPARATOR or PARAGRAPH SEPARATOR inside a line (JS line terminators the
    caller does not split on) stops the lexer the same way. In a ``.js`` file a
    stop drops every skip, earlier lines included.
    """
    if Path(rel_path).suffix.lower() not in _JS_LINE_COMMENT_SUFFIXES:
        return frozenset()
    # A27: a BOM before `#!` defeats ANY shebang (the kernel returns ENOEXEC, and
    # node or a shell no longer sees `#!` at byte 0), so the file runs only
    # through a shell fallback or an explicit interpreter. Skip no line of it,
    # whatever interpreter the shebang names. Review finding 2b: the same holds
    # for any mix of whitespace and BOMs before `#!` (space then BOM, BOM then
    # space, a tab), so all of them fail closed, not only a leading BOM.
    if lines and not lines[0].startswith("#!") and _JUNK_BEFORE_SHEBANG_RE.match(lines[0]):
        return frozenset()
    # A04: Bun parses JSX in `.js` (not in `.mjs` / `.cjs`), where a `//` line
    # inside an element is TEXT; a JSX-tag shape in code fails the file closed.
    jsx_file = Path(rel_path).suffix.lower() == ".js"
    start = 0
    if lines and lines[0].startswith("#!"):
        if _JS_SHEBANG_RE.match(lines[0]) is None:
            return frozenset()
        start = 1
    out: set[int] = set()
    modes: list[int] = []  # -1: template text; n >= 0: inside `${ }` at brace depth n
    block = False
    quote = ""  # a quoted string carried over by a trailing backslash
    for idx in range(start, len(lines)):
        line = lines[idx].rstrip("\r")
        if any(t in line for t in _JS_EXTRA_LINE_TERMINATORS):
            # A04 finding 4: in `.js` a stop drops every skip, earlier ones too
            # (a JSX element the lexer missed may hold them as text).
            return frozenset() if jsx_file else frozenset(out)  # a second JS line hides here: fail closed
        # A04: index just past the last non-space character, so a `<` that ends
        # the line (its tag name may sit on the next line) is found in O(1).
        # Tranche 2: a trailing U+FEFF counts as space here (JSX whitespace).
        tail = _js_ws_tail(line)
        # The `-->` check keeps the full Unicode strip: narrowing it to ASCII
        # (as A28 does for `//` below) would widen a skip.
        if not block and line.lstrip().startswith("-->"):
            return frozenset()  # line-leading HTML-like comment closer: fail closed
        # A28 (review finding 3): only an ASCII space or tab is indentation. A
        # line starting with NBSP, U+001C or another non-ASCII space is lexed as
        # code, never as a `//` comment (stricter).
        body = line.lstrip(" \t")
        if not modes and not block and not quote and body.startswith("//"):
            # A28: a non-ASCII space after `//` (NBSP, U+2003, U+3000, U+001C) is
            # not treated as comment text either (stricter).
            if len(body) == 2 or body[2] in " \t":
                out.add(idx)
            continue  # either way the rest of the line is comment text
        i, n = 0, len(line)
        while i < n:
            if not block and line.startswith("<!--", i):
                # Annex B HTML-like comment (sloppy .js / .cjs): node reads the rest
                # of the line as a comment, so the lexer misreads later quotes and
                # skips a real `//` line. Fail closed for the whole file.
                return frozenset()
            ch = line[i]
            if block:
                end = line.find("*/", i)
                if end < 0:
                    break
                block, i = False, end + 2
                if line[i:].lstrip().startswith("-->"):
                    return frozenset()  # HTML-like comment closer after a block: fail closed
            elif quote:
                if ch == "\\":
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
                i += 1
            elif modes and modes[-1] == -1:  # template text
                if ch == "\\":
                    i += 2
                elif ch == "`":
                    modes.pop()
                    i += 1
                elif line.startswith("${", i):
                    modes.append(0)
                    i += 2
                else:
                    i += 1
            elif line.startswith("//", i):
                break
            elif line.startswith("/*", i):
                block, i = True, i + 2
            elif ch == "/":
                rest = line[i + 1 :]
                if "<!--" in rest:
                    return frozenset()  # HTML-like comment opener: fail closed
                if jsx_file and (_JSX_TAG_SHAPE_RE.search(rest) or rest[: _js_ws_tail(rest)].endswith("<")):
                    # A04: a JSX tag in the passed-over rest, or a `<` ending it
                    # (the tag name may sit on the next line): fail closed.
                    # Tranche 2: a trailing BOM after that `<` is stripped too.
                    return frozenset()
                if "`" in rest or "/*" in rest or rest.endswith("\\") or (modes and ("{" in rest or "}" in rest)):
                    # A04 finding 4: in `.js` a stop drops every skip, earlier ones too
                    return frozenset() if jsx_file else frozenset(out)
                break
            else:
                if jsx_file and _JSX_TAG_SHAPE_RE.match(line, i):
                    return frozenset()  # A04: a JSX tag, so a later `//` line may be element text
                if jsx_file and ch == "<" and i + 1 >= tail:
                    # A04 (review finding 1): `<` ends the line, so the tag name,
                    # `/` or `>` may sit on the next line: fail closed
                    return frozenset()
                if ch in '\x27"':
                    quote = ch
                elif ch == "`":
                    modes.append(-1)
                elif ch == "{" and modes:
                    modes[-1] += 1
                elif ch == "}" and modes:
                    if modes[-1] == 0:
                        modes.pop()  # back to the template text
                    else:
                        modes[-1] -= 1
                i += 1
        if quote and i <= n:
            quote = ""  # unterminated, no trailing backslash: it ends at the line
    return frozenset(out)


def _heredoc_delimiters(line: str) -> list[str]:
    """Delimiters of the heredocs a shell line opens (``<<<`` herestrings excluded)."""
    delims: list[str] = []
    for mo in _HEREDOC_OPEN_RE.finditer(line):
        start = mo.start()
        if line[start + 2 : start + 3] == "<" or (start and line[start - 1] == "<"):
            continue
        delims.append(mo.group(1) or mo.group(2) or mo.group(3))
    return delims


def _bare(dst: str) -> str:
    return dst.strip().strip("'\"")


def _rebase(dst: str, cwd: Path | None, root_n: Path) -> str | None:
    """Re-anchor a RELATIVE destination on the shell's current directory.

    Class B: a relative path is relative to the cwd, and the fold resolves every
    relative path against the plugin root — right only while the cwd IS the
    root. After ``cd "$WORK"`` / ``cd "$(mktemp -d)"`` / ``cd "$1"`` the cwd is
    unknown (``None``) and a relative write cannot be placed → ``None`` (no
    finding, the lenient rule). An anchored destination (``/…``, ``$VAR``,
    ``$0``, ``~``) does not depend on the cwd and is returned unchanged.
    """
    raw = _bare(dst)
    if not raw or raw[0] in "/$~`":
        return dst
    if cwd is None:
        return None
    return dst if cwd == root_n else str(cwd / raw)


# `cd` / `pushd` / `popd` in COMMAND position: line start, or after `;`, `&`,
# `|`, `(`, `{`, or a `then` / `do` / `else` keyword. Group 2 is the target.
_CD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[;&|({]|\b(?:then|do|else)\b)\s*(cd|pushd|popd)\b"
    r"(?:[ \t]+(?:-[LPe@]+[ \t]+|--[ \t]+)*([^\s;&|)]+))?"
)


_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:(?:export|local|readonly|declare(?:\s+-\w+)*)\s+)?([A-Za-z_]\w*)=([^\s;&|]+)"
)
_VAR_REF_RE: Final[re.Pattern[str]] = re.compile(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)")
_ENV_DEFAULT_RE: Final[re.Pattern[str]] = re.compile(r"\$\{(CLAUDE_PLUGIN_ROOT|CLAUDE_PLUGIN_DATA):?[-=][^}]*\}")
_CD_PWD_RE: Final[re.Pattern[str]] = re.compile(r"^\$\(\s*cd\s+(.+?)\s*(?:&&|;)\s*pwd(?:\s+-P)?\s*\)$")


def _quoted_at(line: str, pos: int) -> bool:
    """Line-local quote state before ``pos``. Used only to IGNORE a quoted `cd`
    (``echo "then cd /tmp"``): a misread can only keep the cwd at the plugin
    root, i.e. judge MORE writes — never fewer."""
    quote = ""
    i = 0
    while i < pos:
        ch = line[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        i += 1
    return bool(quote)


class _ShellCwd:
    """The working directory of a shell scope, line by line (class B).

    Block scoping is by INDENTATION: a `cd` on an indented line (a function
    body, a subshell block, an `if` arm) holds only until a line indented LESS
    than it. For a function body that is exactly right; for an `if` arm it
    reverts the cwd to the outer value early — which judges MORE writes, never
    fewer. A `(cd …)` / `$(cd …)` subshell on one line moves the cwd for the
    rest of THAT line only.
    """

    def __init__(self, root_n: Path) -> None:
        self.root_n = root_n
        self.frames: list[tuple[int, Path | None]] = [(-1, root_n)]
        self.dirstack: list[Path | None] = []
        # `NAME=value` assignments seen so far. A `cd "$SCRIPT_DIR"` whose
        # variable was set to `$(cd "$(dirname "$0")" && pwd)` is a cd INTO the
        # plugin — without this every such script would lose its cwd and every
        # later relative in-plugin write would go silent (a false negative).
        self.vars: dict[str, str] = {}

    def current(self) -> Path | None:
        return self.frames[-1][1]

    def _expand(self, raw: str) -> str:
        """Substitute known `$NAME` / `${NAME}` values (bounded depth)."""
        for _ in range(4):
            new = _VAR_REF_RE.sub(lambda m: self.vars.get(m.group(1) or m.group(2), m.group(0)), raw)
            if new == raw:
                break
            raw = new
        # `$(cd DIR && pwd)` IS `DIR` (the idiom that canonicalises a path);
        # unwrapping it lets `$(dirname "$0")/..` reach the self-path fold.
        wrapped = _CD_PWD_RE.match(raw)
        if wrapped is not None:
            raw = _bare(wrapped.group(1))
        # `${CLAUDE_PLUGIN_ROOT:-fallback}` is the plugin root whenever it runs
        # under Claude Code — fold it like the bare variable.
        return _ENV_DEFAULT_RE.sub(r"${\1}", raw)

    def _target(self, target: str | None, cur: Path | None, plugin_root: Path, self_path: str | None) -> Path | None:
        raw = self._expand(_bare(target or ""))
        if not raw or raw == "-":
            return None  # bare `cd` → $HOME; `cd -` → the previous dir
        if raw[0] in "/$~`":
            if _has_unplaceable_param(raw, self_path):
                return None
            folded = _fold_to_plugin_root(raw, plugin_root, self_path)
            if folded is None:
                return None
            p = Path(folded)
            return Path(os.path.normpath(p if p.is_absolute() else self.root_n / p))
        return None if cur is None else Path(os.path.normpath(cur / raw))

    def advance(
        self, line: str, plugin_root: Path, self_path: str | None
    ) -> tuple[Path | None, list[tuple[int, Path | None]]]:
        """(cwd at the start of ``line``, [(column, cwd after each cd)])."""
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            return self.current(), []
        indent = len(line) - len(line.lstrip())
        while len(self.frames) > 1 and self.frames[-1][0] > indent:
            self.frames.pop()
        assign = _ASSIGN_RE.match(line)
        if assign is not None:
            self.vars[assign.group(1)] = _bare(_dest_token(line, assign, 2))
        before = cur = self.current()
        persist: Path | None = before
        changed = False
        events: list[tuple[int, Path | None]] = []
        for mo in _CD_RE.finditer(line):
            pos = mo.start(1)
            if _quoted_at(line, pos):
                continue
            verb = mo.group(1)
            if verb == "popd":
                new = self.dirstack.pop() if self.dirstack else None
            else:
                target = _dest_token(line, mo, 2) if mo.group(2) else None
                new = self._target(target, cur, plugin_root, self_path)
                if verb == "pushd":
                    self.dirstack.append(cur)
            cur = new
            events.append((pos, cur))
            if not line[:pos].rstrip().endswith("("):
                persist, changed = cur, True
        if changed:
            if self.frames[-1][0] == indent:
                self.frames[-1] = (indent, persist)
            else:
                self.frames.append((indent, persist))
        return before, events


def _cwd_at(before: Path | None, events: list[tuple[int, Path | None]], pos: int) -> Path | None:
    """The shell's cwd at column ``pos``: the last `cd` left of it, else ``before``."""
    here = before
    for cd_pos, after in events:
        if cd_pos < pos:
            here = after
    return here


# ────────────────────────────────────────────────────────────────────────
# Issue #248: a Markdown shell-fence chmod of the READER's project path
# ────────────────────────────────────────────────────────────────────────
#
# Documentation routinely tells the reader to `chmod +x .claude/hooks/x.sh` in
# THEIR project. The fold resolves every relative word against the plugin root,
# so such a line fired a blocking RC-164 although the plugin ships no such path.
# The narrowing below is deliberately NOT a working-directory tracker (a cd/pushd
# scan was rejected: `env -C`, `sudo -D`, `builtin cd`, `eval "c""d x"`, `$(…)`,
# aliases, autocd … all move chmod's directory without a cd word, and the per-
# chmod rescan was quadratic). Instead ONE linear pre-pass classifies each fence:
# any sign that the fence MAY change directory or assemble commands keeps today's
# verdict. Every test below fails toward FLAGGING.

# A fence may only be narrowed when EVERY character of it is in this plain set.
# It excludes `$` `` ` `` `(` `<` `\` quotes `{` `[` `*` `?` `~` `!` `;` `&` `|`
# `>` and all non-ASCII, which closes whole families at once: `$(…)`, `${X}` as a
# command word, subshells, function definitions, heredocs, quote/backslash
# assembled words (`c""d`, `c\d` need no eval), brace/glob expansion, history
# expansion, separators chaining a second command. Stricter than the #248 spec.
_MD_SAFE_FENCE_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9 \t._/@+=:,#-]*$")
# Words that change directory, run assembled text, or redefine commands. Case-
# insensitive: on a case-insensitive filesystem `ENV -C dir` runs /usr/bin/env.
# Comment text counts too (prose counts). re2-safe boundaries, no lookaround.
_MD_RISKY_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:cd|pushd|popd|chdir|builtin|eval|exec|source|alias|unalias"
    r"|env|sudo|doas|function|autocd|setopt|shopt|set-location|push-location)"
    r"(?:[^A-Za-z0-9_]|$)",
    re.IGNORECASE,
)
# `.` as a command (`. ./env.sh`) sources a file into the shell.
_MD_DOT_COMMAND_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|\s)\.(?:\s|$)")
# The only commands a narrowable fence may run. A line starting with anything
# else (a bare directory name under zsh/bash autocd, `./x.sh`, a wrapper) keeps
# the finding. Exact lowercase match.
_MD_PLAIN_COMMANDS: Final[frozenset[str]] = frozenset({"chmod", "mkdir", "ls", "touch", "echo", "cat"})
# Directory-change words — in PROSE ("First cd into …") or in ANY fence. Either
# sets a FILE-WIDE flag (#248 review B1): a reader runs the fences of one page in
# one terminal, so `cd "$CLAUDE_PLUGIN_ROOT/hooks"` in fence 1 moves the chmod in
# fence 2 into the plugin. A per-fence flag would have silenced that chmod.
_MD_DIR_CHANGE_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:cd|pushd|popd|chdir|set-location|push-location|autocd)"
    r"(?:[^A-Za-z0-9_]|$)",
    re.IGNORECASE,
)
# `env -C dir` / `env --chdir` / `sudo -D dir` / `sudo --chdir` (combined short
# flags such as `env -iC` included) — the wrappers that move chmod's directory
# without a cd word. Case-insensitive, so `-c` / `-d` count too (stricter).
# Two linear searches, never one pattern with `.*` between the wrapper word and
# the flag: that shape backtracked quadratically on `env env env …` (H1 item 1).
_MD_WRAPPER_HEAD_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|[^A-Za-z0-9_])(?:env|sudo)", re.IGNORECASE)
_MD_WRAPPER_FLAG_RE: Final[re.Pattern[str]] = re.compile(r"\s-[A-Za-z]*[CD]|--chdir", re.IGNORECASE)
_MD_LONG_CHDIR_RE: Final[re.Pattern[str]] = re.compile(r"--chdir", re.IGNORECASE)
_MD_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s")


def _md_wrapper_chdir(line: str) -> bool:
    """True iff an `env` / `sudo` word is followed, later on the line, by a
    directory-changing flag. Linear: one scan for the right-most flag, one scan
    over the wrapper words, each judged in O(1) against that position."""
    last_flag = -1
    for fm in _MD_WRAPPER_FLAG_RE.finditer(line):
        last_flag = fm.start()
    if last_flag < 0:
        return False
    for hm in _MD_WRAPPER_HEAD_RE.finditer(line):
        end = hm.end()
        # The flag either starts exactly at the word end (`--chdir`), or the word
        # is followed by whitespace and the flag sits anywhere after it.
        if _MD_LONG_CHDIR_RE.match(line, end) or (_MD_WS_RE.match(line, end) and last_flag >= end):
            return True
    return False


# Any mention of the plugin's own root, anywhere in the file, means the page may
# send the reader into the plugin tree: no narrowing for that file (#248 review B1).
_MD_PLUGIN_ROOT_MENTION_RE: Final[re.Pattern[str]] = re.compile(
    r"plugin[ _-]?(?:root|dir(?:ectory)?)",
    re.IGNORECASE,
)
# A line that may CREATE or WRITE a path (prose or fence). Every path component
# on such a line counts as created at runtime, so a chmod of it keeps the finding.
_MD_CREATE_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r">|symlink|symboliclink|hardlink|mklink|junction"
    r"|(?:^|[^A-Za-z0-9_])(?:mkdir|cp|mv|install|tee|touch|ln|link|new-item|git|clone|curl|wget|unzip"
    r"|tar|rsync|ditto|scp|sftp|dd|cpio|7z|7za|unar|bsdtar|gunzip|bunzip2|xz|sed|cat"
    r"|printf|echo|mktemp|npm|npx|pnpm|yarn|bun|uv|pip|makedirs|write_text|write_bytes"
    r"|copy|copyfile|copytree|rename|move)(?:[^A-Za-z0-9_]|$)",
    re.IGNORECASE,
)
_MD_COMPONENT_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[\s/\\'\"`$(){}\[\];&|<>=:,*?~!]+")
# Any link-making word anywhere in the file sets the FILE-WIDE flag (H1 item 4):
# a link can be named on one line and chmod-ed through on another, so the
# per-line component set of `_MD_CREATE_LINE_RE` is not enough. `symlink` and
# friends are substrings on purpose (`symlink_to(`, `symlinkSync(`, `SymbolicLink`).
_MD_LINK_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"symlink|symboliclink|hardlink|mklink|junction|(?:^|[^A-Za-z0-9_])ln(?:[^A-Za-z0-9_]|$)",
    re.IGNORECASE,
)
# A chmod target the narrowing may judge: plain ASCII relative segments only
# (no `$`, `~`, glob, quote residue, backslash, absolute path, drive letter).
_MD_LITERAL_REL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*$")
_MD_CHMOD_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^chmod\s")


def _norm_segment(seg: str) -> str:
    """NFC + casefold, trailing dots and spaces stripped.

    macOS/Windows resolve `Scripts/` (or a decomposed accent) to the shipped
    `scripts/`, and Windows drops trailing dots and spaces from a path segment
    (`bin./x` is `bin/x`), so the comparison must too. A segment of only dots or
    spaces becomes the empty string; callers treat that as not judgeable."""
    return unicodedata.normalize("NFC", seg).casefold().rstrip(". ")


class _MdChmodScan(NamedTuple):
    risky_scopes: frozenset[int]  # fences that may change directory / assemble commands
    file_dir_change: bool  # the file may move the reader's directory (any fence/prose)
    created: frozenset[str]  # normalized components of every create/write line


def _md_fence_line_risky(line: str) -> bool:
    """True iff this fence line may change directory or assemble a command."""
    stripped = line.strip()
    if not stripped:
        return False
    if not _MD_SAFE_FENCE_LINE_RE.match(line) or _MD_RISKY_WORD_RE.search(line) or _MD_DOT_COMMAND_RE.search(line):
        return True
    if stripped.startswith("#"):
        return False
    return stripped.split()[0] not in _MD_PLAIN_COMMANDS


def _md_chmod_prepass(lines: list[str], contexts: list[_LineCtx]) -> _MdChmodScan:
    """ONE linear pass over a markdown file (issue #248).

    H1 (red-team 5): the FILE-WIDE directory-change flag is also set by (a) ANY
    fence line, whatever the info string, that is not a plain safe command line
    (an obfuscated `c""d` / `eval` / `source` in another fence moves the reader
    just as a literal `cd` does), (b) any fence-structure doubt reported by the
    tracker, and (c) any link-making word (a link can aim a later chmod into the
    plugin tree under a name this pass never sees on the chmod line).
    """
    risky: set[int] = set()
    dir_change = False
    created: set[str] = set()
    for line, ctx in zip(lines, contexts):
        fence_risky = not ctx.prose and not ctx.marker and _md_fence_line_risky(line)
        if not dir_change and (
            ctx.doubt
            or fence_risky
            or _MD_DIR_CHANGE_WORD_RE.search(line)
            or _MD_PLUGIN_ROOT_MENTION_RE.search(line)
            or _MD_LINK_WORD_RE.search(line)
            or (not ctx.prose and _md_wrapper_chdir(line))
        ):
            dir_change = True
        if ctx.marker:
            continue
        if fence_risky:
            risky.add(ctx.scope)
        if _MD_CREATE_LINE_RE.search(line):
            created.update(_norm_segment(c) for c in _MD_COMPONENT_SPLIT_RE.split(line) if c)
    return _MdChmodScan(frozenset(risky), dir_change, frozenset(created))


def _run_git_stripped(root: str, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    """Run git on the UNTRUSTED plugin with every inherited ``GIT_*`` variable
    dropped (a ``GIT_DIR`` / ``GIT_INDEX_FILE`` / ``GIT_CONFIG_*`` from the caller
    must not redirect what is read) and fsmonitor forced off, so the scanned
    repo's config cannot run a hook (#248 review M3). ``None`` on any failure.

    TRDD-HD4ANIV5: delegates to ``cpv_validation_common._git_run``, the one hardened
    route for git on a plugin under validation, so a later hardening of that helper
    reaches this caller too instead of drifting from a private copy."""
    result = _git_run(root, *args, timeout=30)
    return result if result is not None and result.returncode == 0 else None


def _git_index_stamp(root: str) -> tuple[int, int] | None:
    """(mtime_ns, size) of the git index governing ``root``, or None."""
    result = _run_git_stripped(root, "rev-parse", "--git-path", "index")
    if result is None:
        return None
    index = Path(result.stdout.decode("utf-8", errors="surrogateescape").strip())
    if not index.is_absolute():
        index = Path(root) / index
    try:
        st = index.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


@functools.lru_cache(maxsize=64)
def _plugin_top_level_cached(root: str, _mtime_ns: int, _index_stamp: tuple[int, int] | None) -> frozenset[str] | None:
    """Normalized top-level entry names of ``root``: the directory listing UNION
    the first component of every ``git ls-files`` entry (a tracked file deleted
    from disk still counts). Keyed on the root's mtime (it changes whenever a
    top-level entry is added, removed or renamed) and the index's (mtime, size),
    so the cache cannot go stale. ``None`` when the root cannot be listed — the
    caller keeps the finding."""
    try:
        names = set(os.listdir(root))
    except OSError:
        return None
    # When ``root`` sits inside a PARENT repository, ls-files run from it lists
    # only the paths under ``root`` (relative to it), and any extra name it
    # returns can only ADD to the shipped set — which keeps more findings, never
    # fewer. A git failure leaves the listing, already the on-disk superset.
    result = _run_git_stripped(root, "ls-files", "-z")
    if result is not None:
        for entry in result.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
            if entry:
                names.add(entry.split("/", 1)[0])
    return frozenset(_norm_segment(n) for n in names)


def _plugin_top_level(plugin_root: Path) -> frozenset[str] | None:
    try:
        root = str(plugin_root.resolve())
        return _plugin_top_level_cached(root, plugin_root.stat().st_mtime_ns, _git_index_stamp(root))
    except OSError:
        return None


def _md_segment_shipped(seg: str, top_level: frozenset[str]) -> bool:
    return _norm_segment(seg) in top_level


def _md_reader_project_chmod(
    line: str,
    raw: str,
    scope: int,
    scan: _MdChmodScan,
    written: set[str],
    plugin_root: Path,
    top_cache: dict[str, frozenset[str] | None] | None = None,
) -> bool:
    """True iff a shell-fence chmod names a path of the READER's project (#248).

    Only when: the fence cannot change directory or assemble commands, prose
    mentions no directory change, the chmod is the line's first word (so no
    same-line wrapper such as `env -C` / `sudo -D` / `find -execdir` precedes
    it), the RAW target is a plain literal relative path, the fence did not write
    it, nothing in the file creates its first segment, and the plugin does not
    ship that first segment. Any doubt keeps the finding.
    """
    if scope in scan.risky_scopes or scan.file_dir_change:
        return False
    # One target only: a second operand (`chmod +x foreign/x.sh scripts/a.sh`)
    # would ride along unjudged, so a line with anything after the target keeps it.
    if not _MD_CHMOD_LINE_RE.match(line.strip()) or line.split()[-1] != raw.strip():
        return False
    tok = raw.strip()
    while tok.startswith("./"):
        tok = tok[2:]
    if not _MD_LITERAL_REL_RE.match(tok) or tok in written:
        return False
    segments = tok.split("/")
    if any(s in (".", "..") for s in segments):
        return False
    first = segments[0]
    norm_first = _norm_segment(first)
    # A segment made only of dots/spaces normalizes to "" (Windows strips them):
    # it names no judgeable directory, so the finding stays (H1 item 5).
    if first.startswith("-") or not norm_first or norm_first in scan.created:
        return False
    # One top-level lookup per scanned FILE (``top_cache``), never per chmod: the
    # index stamp costs a git process, and 2000 chmods must stay linear.
    if top_cache is None:
        top_cache = {}
    if "v" not in top_cache:
        top_cache["v"] = _plugin_top_level(plugin_root)
    top_level = top_cache["v"]
    return top_level is not None and not _md_segment_shipped(first, top_level)


# ────────────────────────────────────────────────────────────────────────
# Dependency-install carve-out (issue #324)
# ────────────────────────────────────────────────────────────────────────

# Owner ruling on issue #324: RC-164 must not forbid a runtime dependency
# installed into ${CLAUDE_PLUGIN_DATA}, the pattern the Claude Code docs
# recommend. A package-manager install never reaches a finding (it is not one of
# the write primitives above). A DOWNLOAD written through a redirect, then marked
# executable, does, so it is carved out here, and only when every condition of
# ``_dep_install_cleared_lines`` holds. All patterns are re2-safe (no lookaround).
#
# An EXACT GitHub release asset URL, one literal argument: https only, host
# github.com, no userinfo (`@`), no port (`:`), no query (`?`), no fragment
# (`#`), no percent-escape, and no path segment starting with a dot. Group 1 is
# the tag; the moving `latest` alias is rejected by the caller.
_RELEASE_URL_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}"
        r"/releases/download/([A-Za-z0-9_+-][A-Za-z0-9_.+-]{0,127})/[A-Za-z0-9_+-][A-Za-z0-9_.+-]{0,254}$"
    ),
)
# A SHA-256 digest literal written in the scanned source itself.
_SHA256_HEX_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (re.compile(r"^[0-9a-fA-F]{64}$"),)
# A destination anchored on ${CLAUDE_PLUGIN_DATA} with a literal rest. No segment
# may start with a dot, so `.` and `..` (an escape from the DATA tree) never match.
# Group 1 is the canonical rest (`/bin/tool`).
_DATA_DEST_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"^(?:\$\{CLAUDE_PLUGIN_DATA\}|\$CLAUDE_PLUGIN_DATA)"
        r"((?:/[A-Za-z0-9_+@-][A-Za-z0-9_.+@-]*)+)$"
    ),
)
# The ONLY options a download line may carry (red-team A9: `--url`, a second
# schemeless URL operand, `--resolve`, `--connect-to`, `--proxy`, `-k`,
# `--location-trusted` all slipped through a deny list). Short flags may be
# clustered; the output flag may end a cluster (`-fsSLo FILE`).
_DL_CURL_SHORT: Final[str] = "fsSL"
_DL_CURL_LONG: Final[frozenset[str]] = frozenset(
    {"--fail", "--silent", "--show-error", "--location", "--fail-with-body"}
)
_DL_WGET_SHORT: Final[str] = "q"
_DL_WGET_LONG: Final[frozenset[str]] = frozenset({"--quiet", "--no-verbose"})
_DL_SHA_FLAGS: Final[frozenset[str]] = frozenset(
    {"-c", "--check", "--status", "--quiet", "--strict", "-w", "--warn", "-"}
)
# `set` options a straight-line install scope may use.
_DEP_SET_OPTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (re.compile(r"^[-+][euxo]+$"),)
_DEP_SET_LONG: Final[frozenset[str]] = frozenset({"pipefail", "errexit", "nounset", "xtrace"})
# Scopes with more download candidates than this get no carve-out (the findings
# stay), so the integrity scan below is bounded by 64 x lines, never quadratic.
_DL_MAX_CANDIDATES: Final[int] = 64


def _sh_tokens(line: str) -> list[str] | None:
    """Shell words of ``line`` (quotes removed, `;&|<>()` runs split off), or None.

    No expansion happens; an unbalanced quote returns None (the caller fails closed).
    """
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return None


def _is_sh_punct(tok: str) -> bool:
    return bool(tok) and all(c in "();<>|&" for c in tok)


def _data_dest_rest(tok: str) -> str | None:
    """The canonical rest of a ${CLAUDE_PLUGIN_DATA}-anchored literal path, or None."""
    mo = _DATA_DEST_PATTERNS[0].match(tok)
    return mo.group(1) if mo else None


def _dl_parse_args(body: list[str], curl: bool) -> tuple[list[str], list[str]] | None:
    """``(operands, outputs)`` of a curl / wget argument list, or None on any option not allowed."""
    letter, long_flag = ("o", "--output") if curl else ("O", "--output-document")
    short_ok = _DL_CURL_SHORT if curl else _DL_WGET_SHORT
    long_ok = _DL_CURL_LONG if curl else _DL_WGET_LONG
    operands: list[str] = []
    outs: list[str] = []
    i = 0
    while i < len(body):
        tok = body[i]
        if tok == long_flag:
            if i + 1 >= len(body):
                return None
            outs.append(body[i + 1])
            i += 2
            continue
        if tok.startswith(long_flag + "="):
            outs.append(tok[len(long_flag) + 1 :])
        elif tok.startswith("--"):
            if tok not in long_ok:
                return None
        elif tok.startswith("-") and len(tok) > 1:
            letters = tok[1:]
            if letters.endswith(letter):
                letters = letters[:-1]
                if any(c not in short_ok for c in letters) or i + 1 >= len(body):
                    return None
                outs.append(body[i + 1])
                i += 2
                continue
            if any(c not in short_ok for c in letters):
                return None
        else:
            operands.append(tok)
        i += 1
    return operands, outs


def _release_download(line: str) -> tuple[str, bool] | None:
    """``(rest, via_redirect)`` of a pinned release download into DATA, or None.

    Eligible: one curl / wget command alone on the line, carrying only the allowed
    options, exactly ONE operand that is an exact GitHub release asset URL
    (``_RELEASE_URL_PATTERNS``, tag not `latest`), and exactly one output file:
    curl `-o` / `--output`, wget `-O` / `--output-document`, or (curl only) a
    single plain `>` redirect as the last two words. The output must be a literal
    ${CLAUDE_PLUGIN_DATA}/<rest> path that is not single-quoted.
    """
    if "`" in line or "$(" in line or "\x27$CLAUDE_PLUGIN_DATA" in line or "\x27${CLAUDE_PLUGIN_DATA" in line:
        return None
    toks = _sh_tokens(line.strip())
    if not toks or toks[0] not in ("curl", "wget"):
        return None
    curl = toks[0] == "curl"
    punct = [i for i, t in enumerate(toks) if _is_sh_punct(t)]
    via_redirect = bool(punct)
    if via_redirect:
        p = punct[0]
        if not curl or len(punct) != 1 or toks[p] != ">" or p != len(toks) - 2 or toks[p - 1].isdigit():
            return None
        body, dest = toks[1:p], toks[-1]
    else:
        body, dest = toks[1:], ""
    parsed = _dl_parse_args(body, curl)
    if parsed is None:
        return None
    operands, outs = parsed
    if len(operands) != 1:
        return None
    mo = _RELEASE_URL_PATTERNS[0].match(operands[0])
    if mo is None or mo.group(1).lower() == "latest":
        return None
    if via_redirect:
        if outs:
            return None
    elif len(outs) != 1:
        return None
    else:
        dest = outs[0]
    rest = _data_dest_rest(dest)
    return None if rest is None else (rest, via_redirect)


def _sha256_check_parse(line: str) -> tuple[str, str] | None:
    """``(rest, mode)`` of a SHA-256 check line, or None.

    The ONLY accepted shape: ``echo "<64-hex>  <dest>" | sha256sum -c`` (or
    ``shasum -a 256 -c``), the digest a literal in the source, the dest a literal
    ${CLAUDE_PLUGIN_DATA} path, optionally followed by ``|| exit`` or ``|| exit N``
    with N not 0. ``mode`` is ``"exit"`` with that tail, ``"plain"`` without it
    (the caller then requires an active ``set -e``).
    """
    if "`" in line or "$(" in line:
        return None
    toks = _sh_tokens(line.strip())
    if not toks or toks[0] != "echo":
        return None
    punct = [i for i, t in enumerate(toks) if _is_sh_punct(t)]
    if not punct or toks[punct[0]] != "|":
        return None
    p = punct[0]
    tail: list[str] = []
    if len(punct) == 2 and toks[punct[1]] == "||":
        tail = toks[punct[1] + 1 :]
        if not tail or tail[0] != "exit" or len(tail) > 2:
            return None
        if len(tail) == 2 and (not tail[1].isdigit() or int(tail[1]) == 0):
            return None
        right = toks[p + 1 : punct[1]]
    elif len(punct) == 1:
        right = toks[p + 1 :]
    else:
        return None
    words = " ".join(toks[1:p]).split()
    if len(words) != 2 or not _SHA256_HEX_PATTERNS[0].match(words[0]):
        return None
    rest = _data_dest_rest(words[1].removeprefix("*"))
    if rest is None or not right:
        return None
    flags = right[1:]
    if right[0] == "shasum":
        if "-a256" in flags:
            flags = [f for f in flags if f != "-a256"]
        elif "--algorithm=256" in flags:
            flags = [f for f in flags if f != "--algorithm=256"]
        else:
            for opt in ("-a", "--algorithm"):
                if opt in flags:
                    k = flags.index(opt)
                    if flags[k + 1 : k + 2] != ["256"]:
                        return None
                    flags = flags[:k] + flags[k + 2 :]
                    break
            else:
                return None
    elif right[0] != "sha256sum":
        return None
    if not ({"-c", "--check"} & set(flags)) or not set(flags) <= _DL_SHA_FLAGS:
        return None
    return rest, ("exit" if tail else "plain")


def _sha256_check(line: str, rest: str) -> str | None:
    """The mode of a SHA-256 check of ``${CLAUDE_PLUGIN_DATA}<rest>`` on ``line``, or None."""
    parsed = _sha256_check_parse(line)
    return parsed[1] if parsed is not None and parsed[0] == rest else None


def _errexit_change(line: str) -> bool | None:
    """True for a `set -e` / `set -o errexit`, False for its `+` undo, None otherwise."""
    toks = _sh_tokens(line.strip())
    if not toks or toks[0] != "set":
        return None
    state: bool | None = None
    for k, tok in enumerate(toks[1:], start=1):
        if tok in ("-o", "+o") and toks[k + 1 : k + 2] == ["errexit"]:
            state = tok == "-o"
        elif len(tok) > 1 and tok[0] in "-+" and tok[1] != "-" and "e" in tok[1:]:
            state = tok[0] == "-"
    return state


def _dep_line_kind(line: str) -> str | None:
    """The kind of one code line of an install scope, or None when it is not allowed.

    Red-team rt1: the carve-out applies ONLY to a straight-line script, so a scope
    is eligible only when EVERY code line is one of: a release download, a SHA-256
    check, a `set` of e/u/x/o / pipefail options, a `mkdir`, a three-word `chmod`,
    an `echo` / `printf`, or a run of a literal ${CLAUDE_PLUGIN_DATA} path. Any
    shell operator outside those shapes (`;`, `&`, `&&`, `||`, a pipe, a redirect,
    a subshell or group, a heredoc), any command substitution, and any other
    command (if / for / while / case, a function definition, alias, source or `.`,
    eval, exec, trap, export, command, builtin, an assignment such as PATH, IFS,
    BASH_ENV or ENV) returns None, and the whole scope keeps its findings.
    """
    if "`" in line or "$(" in line or "<(" in line or ">(" in line:
        return None
    if _release_download(line) is not None:
        return "download"
    if _sha256_check_parse(line) is not None:
        return "check"
    toks = _sh_tokens(line.strip())
    if not toks or any(_is_sh_punct(t) for t in toks):
        return None
    head = toks[0]
    if head == "set":
        ok = len(toks) > 1 and all(_DEP_SET_OPTION_PATTERNS[0].match(t) or t in _DEP_SET_LONG for t in toks[1:])
        return "set" if ok else None
    if head == "mkdir":
        return "mkdir"
    if head == "chmod" and len(toks) == 3:
        return "chmod"
    if head in ("echo", "printf"):
        return "echo"
    if _data_dest_rest(head) is not None:
        return "run"
    return None


def _mentions_dest(line: str, rest: str) -> bool:
    """True iff ``line`` may name ``${CLAUDE_PLUGIN_DATA}<rest>`` (fails closed).

    Every line is tokenized (no substring fast path, red-team rt1 A6-A8): the file
    name as a whole word or a path tail, or the canonical path, counts; an
    unparseable line counts too.
    """
    base = rest.rsplit("/", 1)[-1]
    toks = _sh_tokens(line.strip())
    if toks is None:
        return True
    return any(t == base or t.endswith("/" + base) or _data_dest_rest(t) == rest for t in toks)


def _dep_install_cleared_lines(lines: list[str], contexts: list["_LineCtx"]) -> dict[int, str]:
    """Lines whose RC-164 finding a verified dependency download clears (issue #324).

    Maps a line index to the DATA rest it may write (the download redirect) or mark
    executable (a chmod of it). A shell scope (a shell script, or one shell-tagged
    Markdown fence) is ELIGIBLE only when it is a straight-line script: every code
    line has a ``_dep_line_kind`` (no function, alias, source, eval, exec, trap,
    export, assignment, conditional, loop, subshell, operator chain, heredoc or
    command substitution anywhere in it), and every run line comes after every
    other line and runs a downloaded path. In an eligible scope a download at
    line i is VERIFIED only when:

    1. ``_release_download`` accepts line i (exact GitHub release asset URL, the
       allowed options only, one literal ${CLAUDE_PLUGIN_DATA} output);
    2. a later line j is ``_sha256_check`` of that same output, ending in
       ``|| exit`` / ``|| exit N`` (N not 0), or plain while `set -e` is in effect
       at j (line order is exact: the scope has no branch);
    3. no other line of the scope names the output (``_mentions_dest``) except,
       after j, a chmod of it or a run of it.

    Cleared: the redirect of line i, and each such chmod line after j. Nothing
    else: Python and JS writes, `~/.claude/plugins/data` literals, computed URLs
    and computed digests all keep their findings. The SHA-256 proves the integrity
    of the download, not trust in its publisher: any github.com owner qualifies.
    Residual (disclosed): the inherited environment (PATH, exported functions,
    BASH_ENV of the caller) is trusted, as for any hook command.
    """
    by_scope: dict[int, list[int]] = {}
    delims: list[str] = []
    scope = -1
    for idx, line in enumerate(lines):
        ctx = contexts[idx]
        if ctx.scope != scope:
            scope, delims = ctx.scope, []
        if delims:
            # A heredoc body is content, not code. Its opener line is never an
            # allowed kind, so a scope holding one is not eligible anyway.
            if line.strip() == delims[0]:
                delims.pop(0)
            continue
        if not ctx.shell or ctx.marker:
            continue
        delims.extend(_heredoc_delimiters(line))
        by_scope.setdefault(scope, []).append(idx)

    cleared: dict[int, str] = {}
    for idxs in by_scope.values():
        code = [k for k in idxs if lines[k].strip() and not lines[k].strip().startswith("#")]
        kinds = {k: _dep_line_kind(lines[k]) for k in code}
        if any(v is None for v in kinds.values()):
            continue
        cands = [(k, dl) for k in code if kinds[k] == "download" for dl in [_release_download(lines[k])] if dl]
        if not cands or len(cands) > _DL_MAX_CANDIDATES:
            continue
        runs = [k for k in code if kinds[k] == "run"]
        others = [k for k in code if kinds[k] != "run"]
        downloaded = {rest for _, (rest, _) in cands}
        if runs and (
            min(runs) < max(others, default=-1)
            or any(_data_dest_rest((_sh_tokens(lines[k].strip()) or [""])[0]) not in downloaded for k in runs)
        ):
            continue
        errexit: dict[int, bool] = {}
        on = False
        for k in code:
            errexit[k] = on
            change = _errexit_change(lines[k])
            if change is not None:
                on = change
        for i, (rest, via_redirect) in cands:
            verify = next(
                (
                    j
                    for j in code
                    if j > i
                    and kinds[j] == "check"
                    and (mode := _sha256_check(lines[j], rest)) is not None
                    and (mode == "exit" or errexit[j])
                ),
                None,
            )
            if verify is None:
                continue
            chmods: list[int] = []
            clean = True
            for k in code:
                if k in (i, verify) or not _mentions_dest(lines[k], rest):
                    continue
                toks = _sh_tokens(lines[k].strip()) or []
                if k > verify and kinds[k] == "chmod" and _data_dest_rest(toks[2]) == rest:
                    chmods.append(k)
                elif k > verify and kinds[k] == "run" and _data_dest_rest(toks[0]) == rest:
                    continue
                else:
                    clean = False
                    break
            if not clean:
                continue
            if via_redirect:
                cleared[i] = rest
            for k in chmods:
                cleared[k] = rest
    return cleared


def _dep_cleared(cleared: dict[int, str], idx: int, dst: str) -> bool:
    """True iff line ``idx`` is a cleared dependency-install line for ``dst``."""
    rest = cleared.get(idx)
    return rest is not None and _data_dest_rest(_bare(dst)) == rest


def inplugin_script_write_findings(
    content: str,
    rel_path: str,
    plugin_root: Path,
) -> list[WriteFinding]:
    """Scan ``content`` for writes that create / modify a SCRIPT file inside the
    plugin tree (ROOT or DATA) and are NOT verbatim copies.

    Dispatch (TRDD-ETDWX70R): a ``.py`` file that PARSES has its PYTHON write
    primitives judged by the AST path ONLY — those are the sole overlap between
    the two paths, so suppressing exactly them is what "no regex double-report"
    buys. The SHELL surface of the same file (a heredoc, a ``sed -i``, a ``>``
    redirect, a ``chmod +x`` — all reachable from Python through
    ``os.system`` / ``subprocess``) is NOT visible to the AST walk, so the regex
    path still runs over it; dropping it would be a straight false negative
    against the pre-TRDD behaviour. A ``SyntaxError`` falls back to the full
    regex path (fail-closed, the RC-70 idiom); ``.md`` / ``.sh`` / anything else
    uses the full regex path, which now folds the script's own location too.

    ``rel_path`` is the file's plugin-relative path — the finding message AND
    the ``self_path`` the ``__file__`` fold (AST) and, for a shell script only,
    the ``$0`` fold (regex) resolve against.
    """
    if Path(rel_path).suffix.lower() in _PY_SOURCE_SUFFIXES:
        from cpv_write_sink_ast import collect_ast_write_sinks  # local: import cycle

        sinks = collect_ast_write_sinks(content, rel_path)
        if sinks is not None:
            findings = _ast_path_findings(sinks, rel_path, plugin_root)
            seen = {f.line_no for f in findings}
            findings.extend(
                f
                for f in _regex_path_findings(content, rel_path, plugin_root, include_py_patterns=False)
                if f.line_no not in seen
            )
            return findings

    return _regex_path_findings(content, rel_path, plugin_root)


def _regex_path_findings(
    content: str,
    rel_path: str,
    plugin_root: Path,
    include_py_patterns: bool = True,
    *,
    skip_js_comments: bool = True,
) -> list[WriteFinding]:
    """The line-oriented scan (heredoc, chmod, Python primitives, shell writes).

    ``include_py_patterns=False`` drops ONLY ``_PY_WRITE_PATTERNS`` — used when
    the AST path already judged this file's Python writes, so the shell surface
    embedded in it is still scanned without double-reporting.

    Markdown (see ``_line_contexts``): each fence is its own scope, prose outside
    fences is judged by the class A / C rules, and a documentation-only file's
    prose is not scanned at all. Shell scopes (a shell script, a shell-tagged
    fence) additionally track the working directory (class B, ``_ShellCwd``).
    """
    # A JSON Lines file is a stream of DATA records: no Claude Code surface
    # executes it or loads it as instructions, so there is no program whose
    # write RC-164 could be judging. Census: a detector-bench corpus record
    # quoting `chmod +x evil.sh` as test input fired a blocking RC-164.
    if Path(rel_path).suffix.lower() in _DATA_ONLY_SUFFIXES:
        return []
    findings: list[WriteFinding] = []
    lines = content.split("\n")
    self_path = rel_path if _is_shell_script(rel_path, lines) else None
    doc_only = is_documentation_only_path(rel_path)
    instruction_file = _agent_loads_path_as_instructions(rel_path)  # issue 317: no sentence clearing there
    contexts = _line_contexts(lines, rel_path, self_path is not None)
    # Issue #317: whole-line `//` comments of a JS / TS source (lexer-gated).
    # Tranche 2: `skip_js_comments=False` is the internal second pass that
    # judges those lines as a shell would (see the INFO row at the end).
    js_comments = _js_line_comment_lines(lines, rel_path) if skip_js_comments else frozenset()
    # Issue #248: one linear pre-pass, never a per-chmod rescan (O(n), not O(n²)).
    md_scan = _md_chmod_prepass(lines, contexts) if rel_path.lower().endswith((".md", ".markdown")) else None
    test_js = _is_js_test_path(rel_path)
    md_top: dict[str, frozenset[str] | None] = {}
    root_n = Path(os.path.normpath(plugin_root))
    # Issue #324: one pre-pass, only when the file names a release download at all.
    dep_cleared = _dep_install_cleared_lines(lines, contexts) if "releases/download/" in content else {}
    unresolved_chmod: list[int] = []
    scope = -1
    cwd = _ShellCwd(root_n)
    written: set[str] = set()
    heredoc_delims: list[str] = []

    for idx, line in enumerate(lines):
        line_no = idx + 1
        ctx = contexts[idx]
        if ctx.scope != scope:
            # A new fence is a new program: its cwd and its written files are
            # its own, never inherited from the fence before it.
            scope = ctx.scope
            cwd = _ShellCwd(root_n)
            written = set()
            heredoc_delims = []
        if ctx.marker:
            continue
        if ctx.prose:
            # Class C (part 1): a documentation-only surface (CHANGELOG,
            # README, docs/) is prose for a HUMAN reader — it is not a program
            # and no agent loads it as instructions, so no sentence in it can
            # perform the write RC-164 judges.
            if doc_only:
                continue
            # Class A: a line-leading `>` in markdown prose is a BLOCKQUOTE
            # marker (`  > resolve_pillar_scripts.sh — …`), never a redirect.
            # Inside a fence the same `>` IS a redirect and is left alone.
            line = _BLOCKQUOTE_RE.sub("", line, count=1)

        # Heredoc bodies are file CONTENT, not commands: a `cd` written into a
        # generated script must not move this script's cwd.
        if heredoc_delims:
            if line.strip() == heredoc_delims[0]:
                heredoc_delims.pop(0)
            cwd_events: list[tuple[int, Path | None]] = []
            cwd_before = cwd.current()
        elif ctx.shell:
            cwd_before, cwd_events = cwd.advance(line, plugin_root, self_path)
            heredoc_delims.extend(_heredoc_delimiters(line))
        else:
            cwd_before, cwd_events = root_n, []

        stripped = line.strip()
        if not stripped or stripped.startswith("#") or idx in js_comments:
            continue
        # Issue 338: in a JS/TS test file a line that is only one quoted string (an element of a table of
        # example commands) is data handed to the code under test, not a command the file runs. WHY only in a
        # file that cannot start a process and exports nothing: a loop over the table, or a call written over
        # several lines, runs the text of such a line (TRDD-V6BS5LXD).
        if test_js and _LONE_STRING_LINE_RE.match(line) and _only_data_for_tests(content):
            continue
        # Copy carve-out FIRST — a verbatim copy is always ALLOWED, even when
        # its destination is in-plugin (that is the rule's whole point).
        if _line_is_copy(line):
            continue

        # ── Heredoc writes (recover BOTH the destination and the body so a
        # body-shebang can satisfy the script-gate for an extension-less file).
        heredoc_hit = False
        for pat in _HEREDOC_REDIRECT_PATTERNS:
            mo = pat.search(line)
            if mo is None:
                continue
            dst = mo.group(1)
            written.add(_bare(dst))
            judged = _rebase(dst, _cwd_at(cwd_before, cwd_events, mo.start(1)), root_n)
            if judged is None or not _destination_in_tree(judged, plugin_root, self_path):
                continue  # lenient — unresolvable / out-of-tree destination
            # Issue 317: a prose sentence that only NAMES the command as an example, such as
            # "(cat > s.sh <<'EOF'), keeping the body", ends the heredoc opener with sentence
            # punctuation. A shell line cannot continue a heredoc opener with "," or ".", so
            # that text is a mention and writes nothing. A bare opener line, an opener followed
            # by a shell operator, and every heredoc inside a fence keep firing.
            if ctx.prose and not instruction_file and _prose_sentence_follows_heredoc(line, mo.end() - 2):
                break
            body = _heredoc_body_after(lines, idx)
            is_script = _is_script_destination(dst) or (body is not None and _body_starts_with_shebang(body))
            if is_script:
                findings.append(
                    WriteFinding(
                        line_no,
                        f"in-plugin script generated via heredoc into '{dst}' "
                        f"(generate/edit of an unscanned in-plugin script is "
                        f"forbidden; only a verbatim copy is allowed) [{rel_path}]",
                    )
                )
                heredoc_hit = True
            break
        if heredoc_hit:
            continue

        # ── chmod +x on an in-plugin path makes that path a runnable script.
        # Class C (part 2): a chmod in markdown PROSE never counts, on any
        # surface. chmod creates no content, so on its own it cannot put an
        # unscanned script in the tree; RC-164 uses it only as script EVIDENCE
        # for a write in the same program — and prose has no program flow. A
        # prose instruction that really generates a script carries the WRITE,
        # which is still judged on an instruction-loadable surface. Inside a
        # fence (and in every non-markdown file) chmod keeps firing.
        chmod_hit = False
        for pat in () if ctx.prose else _CHMOD_EXEC_PATTERNS:
            is_os_chmod = "os\\.chmod" in pat.pattern
            # ``os.chmod`` is a PYTHON primitive — part of the overlap the AST
            # path already judges (and judges better: it reads the mode bits,
            # where this pattern flags any mode at all). The shell ``chmod +x``
            # form stays, because a shell command inside a string is invisible
            # to the AST walk.
            if not include_py_patterns and is_os_chmod:
                continue
            mo = pat.search(line)
            if mo is None:
                continue
            # The generate-then-chmod pairing is trusted only in a SHELL scope:
            # elsewhere (a Python docstring, a JS comment) "> on" and "chmod +x
            # on" are two sentences, not a program writing then marking `on`.
            target = _chmod_target(
                mo.group(1),
                is_os_chmod,
                lines,
                idx,
                rel_path,
                plugin_root,
                self_path,
                written if ctx.shell else set(),
            )
            if target is None:
                if is_os_chmod:
                    unresolved_chmod.append(line_no)  # unplaceable root → T3
                break
            target_judged = _rebase(target, _cwd_at(cwd_before, cwd_events, mo.start()), root_n)
            # Issue #248: a plain shell-fence chmod of a path the plugin does not
            # ship is the READER's project path (see `_md_reader_project_chmod`).
            reader_path = (
                md_scan is not None
                and ctx.shell
                and not is_os_chmod
                and _md_reader_project_chmod(line, mo.group(1), ctx.scope, md_scan, written, plugin_root, md_top)
            )
            if (
                not reader_path
                and target_judged is not None
                and _destination_in_tree(target_judged, plugin_root, self_path)
                # Issue #324: chmod of a VERIFIED release download into DATA.
                and not _dep_cleared(dep_cleared, idx, target)
            ):
                findings.append(
                    WriteFinding(
                        line_no,
                        f"in-plugin path '{target.strip()}' made executable "
                        f"(chmod +x) — marks an in-plugin script as runnable "
                        f"[{rel_path}]",
                    )
                )
                chmod_hit = True
            break
        if chmod_hit:
            continue

        # ── Python write primitives.
        py_hit = False
        for pat in _PY_WRITE_PATTERNS if include_py_patterns else ():
            mo = pat.search(line)
            if mo is None:
                continue
            dst = mo.group(1)
            if _NAME_CAPTURE_RE.match(dst.strip()):
                # Pattern 3 captures a VARIABLE NAME (`VAR.write_text(...)`), so
                # the script-gate below was reading a bare identifier and could
                # never fire. Resolve the name to its literal tail first.
                lo, hi = _fence_bounds(lines, idx, rel_path)
                resolved = _resolve_name_destination(lines, lo, hi, idx, dst.strip())
                if resolved is None:
                    continue  # unresolvable name → no in-tree evidence → PASS
                dst = resolved
            judged = _rebase(dst, _cwd_at(cwd_before, cwd_events, mo.start(1)), root_n)
            tier = None if judged is None else _regex_tier(judged, plugin_root, self_path)
            if tier is None:
                continue
            findings.append(
                WriteFinding(
                    line_no,
                    f"in-plugin script written via Python primitive to '{dst.strip()}' "
                    f"(generate/edit of an unscanned in-plugin script is forbidden; "
                    f"only a verbatim copy is allowed) [{rel_path}]"
                    if tier == "critical"
                    else f"in-plugin write to '{dst.strip()}' has an UNRESOLVED tail under "
                    f"an in-plugin prefix — the fold cannot prove whether a script "
                    f"lands inside the plugin tree [{rel_path}]",
                    tier,
                )
            )
            py_hit = True
            break
        if py_hit:
            continue

        # ── Shell write primitives (`> DST`, `>> DST`, `tee DST`, `sed -i`).
        for pat in _SHELL_WRITE_PATTERNS:
            mo = pat.search(line)
            if mo is None:
                continue
            # Issue #281: a prose breadcrumb separator is not a redirect (proof at _prose_gt_is_separator).
            if ctx.prose and pat is _SHELL_WRITE_PATTERNS[0] and _prose_gt_is_separator(line, mo.start(), mo.end(1)):
                continue
            if ctx.prose and not instruction_file and _prose_sentence_follows_heredoc_after(line, mo.end(1)):
                continue  # issue 317: the sentence names `cat > f <<'EOF'` as an example
            dst = _dest_token(line, mo)
            written.add(_bare(dst))
            # Issue #324: the redirect of a VERIFIED release download into DATA
            # (see ``_dep_install_cleared_lines``) is a dependency install.
            if _dep_cleared(dep_cleared, idx, dst):
                break
            judged = _rebase(dst, _cwd_at(cwd_before, cwd_events, mo.start(1)), root_n)
            tier = None if judged is None else _regex_tier(judged, plugin_root, self_path)
            if tier is None:
                continue
            findings.append(
                WriteFinding(
                    line_no,
                    f"in-plugin script written via shell redirect to '{dst.strip()}' "
                    f"(generate/edit of an unscanned in-plugin script is forbidden; "
                    f"only a verbatim copy is allowed) [{rel_path}]"
                    if tier == "critical"
                    else f"in-plugin write to '{dst.strip()}' has an UNRESOLVED tail under "
                    f"an in-plugin prefix — the fold cannot prove whether a script "
                    f"lands inside the plugin tree [{rel_path}]",
                    tier,
                )
            )
            break

    if unresolved_chmod:
        findings.append(_t3_aggregate(unresolved_chmod, rel_path))
    # Tranche 2 (lane-b holds A01-A03, option (b)): a skipped `//` line is not
    # silent. Re-run this same scan with the skip OFF and keep only its critical
    # findings on skipped lines: the judge is reused, never re-implemented, so
    # "would otherwise have been critical" means exactly that. It adds ONE info
    # row per file and never alters a finding of the first pass.
    # Cost gate (review finding: nearly every JS / TS file has a `//` comment):
    # the second pass runs only when a skipped line matches one of the four
    # pattern sets. Sound, not a heuristic: every finding branch above starts
    # with `pat.search(line)` on one of these sets, so a skipped line that
    # matches none of them can never yield a finding in the second pass.
    if (
        skip_js_comments
        and js_comments
        and any(
            pat.search(lines[i])
            for i in js_comments
            for pat in (
                *_HEREDOC_REDIRECT_PATTERNS,
                *_CHMOD_EXEC_PATTERNS,
                *_PY_WRITE_PATTERNS,
                *_SHELL_WRITE_PATTERNS,
            )
        )
    ):
        unskipped = _regex_path_findings(content, rel_path, plugin_root, include_py_patterns, skip_js_comments=False)
        hidden = [f.line_no for f in unskipped if f.tier == "critical" and f.line_no - 1 in js_comments]
        if hidden:
            findings.append(_js_comment_skip_info(hidden, rel_path))
    return findings


def _t3_aggregate(sites: list[int], rel_path: str) -> WriteFinding:
    """ONE non-blocking T3 advisory for every unplaceable script write in a file."""
    ordered = sorted(set(sites))
    shown = ", ".join(str(n) for n in ordered[:3])
    more = "" if len(ordered) <= 3 else f", … (+{len(ordered) - 3} more)"
    return WriteFinding(
        ordered[0],
        f"{len(ordered)} script write(s) in this file are anchored to a root "
        f"the fold cannot place (a hoisted or parameter-anchored path), so "
        f"CPV cannot decide whether they land inside the plugin tree — "
        f"line(s) {shown}{more}. Advisory only: re-express the destination "
        f"through ${{CLAUDE_PLUGIN_DATA}} or a literal path to make it "
        f"decidable [{rel_path}]",
        "info",
    )


def _js_comment_skip_info(sites: list[int], rel_path: str) -> WriteFinding:
    """ONE non-blocking advisory for the write-shaped `//` lines a JS / TS file skipped.

    Tranche 2, lane-b holds A01-A03, main-agent decision option (b): the issue
    317 skip is right for a JS runtime, but `sh x.js` runs the same `// ; <write>`
    line as a command. The skip is therefore STATED, not silent: one INFO row
    per file (never per line, so the advisory cannot flood the report), listing
    the skipped lines that would otherwise have been a critical finding. INFO
    never blocks, so the issue 317 false-positive fix keeps its effect.
    """
    ordered = sorted(set(sites))
    shown = ", ".join(str(n) for n in ordered[:3])
    more = "" if len(ordered) <= 3 else f", … (+{len(ordered) - 3} more)"
    return WriteFinding(
        ordered[0],
        f"{len(ordered)} whole-line // comment line(s) carrying an in-plugin "
        f"script write were skipped as comments; a shell would run them as "
        f"commands if this file is run through sh — line(s) {shown}{more}. "
        f"Advisory only: a JS runtime never runs them [{rel_path}]",
        "info",
    )


# ────────────────────────────────────────────────────────────────────────
# AST path — tiering (TRDD-ETDWX70R)
# ────────────────────────────────────────────────────────────────────────


def _ast_path_findings(sinks: list["AstWriteSink"], rel_path: str, plugin_root: Path) -> list[WriteFinding]:
    """Tier every AST write sink; aggregate the T3 sites into ONE info."""
    findings: list[WriteFinding] = []
    seen_lines: set[int] = set()
    unresolved_sites: list[int] = []

    for sink in sinks:
        if sink.copy_idiom:
            continue
        rendered = sink.rendered
        is_script = sink.script_evidence is not None or (
            rendered.literal_tail is not None and _tail_has_script_suffix(rendered.literal_tail)
        )
        if rendered.has_unknown_prefix:
            # No placeable root — the destination can be neither proven in-tree
            # nor proven out of it, so it can only ever be the T3 advisory.
            if is_script:
                unresolved_sites.append(sink.line_no)
            continue
        foldable = rendered.foldable
        in_tree = bool(foldable.strip()) and _destination_in_tree(foldable, plugin_root, rel_path)
        if in_tree:
            if is_script:
                tier = "critical"
                why = (
                    "shebang body"
                    if sink.script_evidence == "shebang"
                    else "chmod +x"
                    if sink.script_evidence == "chmod"
                    else "script suffix"
                )
                message = (
                    f"in-plugin script written via {sink.sink} to "
                    f"'{sink.dest_text[:120]}' ({why}; generate/edit of an unscanned "
                    f"in-plugin script is forbidden; only a verbatim copy is allowed) "
                    f"[{rel_path}]"
                )
            elif rendered.literal_tail is None:
                # T2 — the PREFIX lands in-plugin but the final component is
                # computed, so the fold cannot say whether a script lands in the
                # tree. Blocking for BOTH anchor kinds: a non-blocking DATA tier
                # would re-open the #152 staged-daemon hole.
                tier = "major"
                message = (
                    f"in-plugin write via {sink.sink} to '{sink.dest_text[:120]}' has an "
                    f"UNRESOLVED final component under an in-plugin prefix — the fold "
                    f"cannot prove whether a script lands inside the plugin tree "
                    f"[{rel_path}]"
                )
            else:
                continue  # literal, non-script tail → today's verdict (nothing)
            if sink.line_no in seen_lines:
                continue
            seen_lines.add(sink.line_no)
            findings.append(WriteFinding(sink.line_no, message, tier))

    if unresolved_sites:
        findings.append(_t3_aggregate(unresolved_sites, rel_path))

    return findings
