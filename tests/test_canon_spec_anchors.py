"""Every Generator anchor in the publishing canon spec must still resolve.

WHY: the spec anchors on MODULE (`symbol`, ...) pairs, never line numbers, so a
merge that moves code cannot invalidate it. A rename or a deletion still can,
and a stale anchor is worse than a stale line number: it looks stable. The
module resolves to exactly one `scripts/**.py` file by path (a dotted ref such
as `cpvppc.verify` is a path, a bare stem such as `publish` is a file name), and
every inner span must appear in that module source. Inner spans are matched by
word, not by AST: the publish stages the spec anchors (`stage_commit_and_push`)
are GENERATED text inside `gen_publish_py`, so they exist only as string
content of the generator, never as module-level symbols.
"""

from __future__ import annotations

import re
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
SPEC = Path(__file__).resolve().parent.parent / "design" / "specs" / "cpv-publishing-canon-spec.md"
ANCHOR_RE = re.compile(r"Generator anchor: (.+)")


def _anchors() -> list[tuple[str, list[str]]]:
    """Yield (module, inner spans) groups: a span that resolves to a module starts a group.

    One clause may name two modules (`a` (`x`); the self-entry: `b` (`y`)), so the
    grouping follows resolution, not position: the first span always opens a group,
    and any later span that resolves to a script module opens the next one.
    """
    text = SPEC.read_text(encoding="utf-8")
    anchors: list[tuple[str, list[str]]] = []
    for match in ANCHOR_RE.finditer(text):
        current: tuple[str, list[str]] | None = None
        for span in re.findall(r"`([^`]+)`", match.group(1)):
            if current is None or _resolve_module(span) is not None:
                if current is not None:
                    anchors.append(current)
                current = (span, [])
            else:
                current[1].append(span)
        if current is not None:
            anchors.append(current)
    return anchors


def _resolve_module(ref: str) -> Path | None:
    """Resolve a module ref to exactly one file: dotted refs are paths, bare refs are stems."""
    if "." in ref:
        path = SCRIPTS / (ref.replace(".", "/") + ".py")
        return path if path.is_file() else None
    hits = sorted(SCRIPTS.rglob(f"{ref}.py"))
    return hits[0] if len(hits) == 1 else None


def test_the_spec_exists_and_declares_anchors() -> None:
    assert _anchors(), "no Generator anchor clauses found: the spec format changed"


def test_every_generator_anchor_resolves_to_one_script_module() -> None:
    missing = sorted(ref for ref, _ in _anchors() if _resolve_module(ref) is None)
    assert not missing, f"anchors name modules no single script file matches: {missing}"


def test_every_inner_span_appears_in_its_anchor_module() -> None:
    bad = []
    for ref, inner in _anchors():
        path = _resolve_module(ref)
        if path is None:
            continue
        source = path.read_text(encoding="utf-8", errors="ignore")
        for span in inner:
            words = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", span)
            if not all(re.search(rf"\b{re.escape(w)}\b", source) for w in words):
                bad.append((ref, span, str(path)))
    assert not bad, f"inner spans not found in their anchor module: {bad}"


def test_anchors_carry_no_line_numbers() -> None:
    """A line-number cite would drift with every merge; the format is symbol-only."""
    for ref, inner in _anchors():
        for span in (ref, *inner):
            assert not re.search(r":\d+|\bL\d+\b|\bline \d+", span), f"anchor carries a line number: {span}"
