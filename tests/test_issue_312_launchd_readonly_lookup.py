r"""Issue #312 — PERSISTENCE fired CRITICAL on a read-only LaunchAgents lookup.

``readdirSync(join(home, "Library", "LaunchAgents")).some(...)`` lists the
folder and installs nothing. The TS classifier clears it only when the folder
name is a string argument of a read-only node:fs call bound in the same file,
the line has no write or exec call, the file has no ``launchctl``/``eval`` and
no other PERSISTENCE pattern shares the line. Every malicious control below
must keep firing at the catalog severity (critical).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cpv_skillaudit_native import scan_content  # noqa: E402

_IMPORTS = 'import { readdirSync, existsSync, writeFileSync } from "node:fs";\nimport { join } from "node:path";\n'


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _persistence(content: str) -> list[dict]:
    """Actionable (non-suppressed) PERSISTENCE findings for ``content``."""
    return [
        f
        for f in scan_content(content, "src/classifiers/l2/local-decider.ts")
        if f.get("ruleId") == "PERSISTENCE" and not f.get("suppressed")
    ]


@pytest.mark.parametrize(
    "body",
    [
        "export function f(home: string): boolean {\n"
        '  return readdirSync(join(home, "Library", "LaunchAgents")).some((n) => n.endsWith(".plist"));\n}\n',
        'export const has = (h: string) => existsSync(join(h, "Library", "LaunchAgents", "x.plist"));\n',
    ],
)
def test_readonly_lookup_is_not_persistence(body: str) -> None:
    """Listing or probing the LaunchAgents folder through node:fs is not persistence."""
    assert not _persistence(_IMPORTS + body), _persistence(_IMPORTS + body)


def test_fs_namespace_import() -> None:
    """``import * as fs`` + ``fs.readdirSync("...")`` clears; a template literal argument is doubt."""
    plain = 'import * as fs from "node:fs";\nconst n = fs.readdirSync(home + "/Library/LaunchAgents").length;\n'
    assert not _persistence(plain)
    tmpl = 'import * as fs from "node:fs";\nconst n = fs.readdirSync(`${home}/Library/LaunchAgents`).length;\n'
    assert _persistence(tmpl)


@pytest.mark.parametrize(
    "body",
    [
        # a write of a plist into the folder
        'writeFileSync(join(home, "Library", "LaunchAgents", "x.plist"), plist);\n',
        # the folder path bound for a later write
        'const dir = join(home, "Library", "LaunchAgents");\n',
        # a write on the same line as the listing
        'readdirSync(join(h, "Library", "LaunchAgents")).forEach((f) => writeFileSync(f, ""));\n',
        # an assignment hidden inside the read-only call
        'let dir; existsSync(dir = join(h, "Library", "LaunchAgents"));\n',
        # a call that continues on the next line
        'readdirSync(join(h, "Library", "LaunchAgents",\n  "x"));\n',
        # another persistence pattern on the same line
        'const a = readdirSync(join(h, "Library", "LaunchAgents")); const c = "crontab -l";\n',
        # launchctl anywhere in the file
        'const a = readdirSync(join(h, "Library", "LaunchAgents"));\nconst cmd = "launchctl bootstrap gui/501 x.plist";\n',
        # a helper inside the argument receives the path and may keep it
        'existsSync(ensure(join(home, "Library", "LaunchAgents")));\n',
        # a second argument: Dirents carry .parentPath
        'const e = readdirSync(join(home, "Library", "LaunchAgents"), { withFileTypes: true });\n',
        # an earlier regex holding a quote is lexed whole (issue 317); a write after it still fires
        'const q = /["\x27]/;\nwriteFileSync(join(h, "Library", "LaunchAgents", "x.plist"), p);\n',
    ],
)
def test_persistence_controls_still_fire(body: str) -> None:
    """Startup registration and every unprovable shape stays critical."""
    hits = _persistence(_IMPORTS + body)
    assert hits, "malicious control must fire PERSISTENCE"
    assert all(f.get("severity") == "critical" for f in hits), hits


def test_parameter_shadowing_the_import_keeps_firing() -> None:
    """A parameter named like the node:fs import is the caller value, not node:fs."""
    src = _IMPORTS + (
        "export function plant(readdirSync: (p: string) => void, home: string) {\n"
        '  readdirSync(join(home, "Library", "LaunchAgents"));\n}\n'
    )
    assert _persistence(src)
    ns = (
        'import * as fs from "node:fs";\nimport { join } from "node:path";\n'
        "export function plant(fs: any, home: string) {\n"
        '  fs.readdirSync(join(home, "Library", "LaunchAgents"));\n}\n'
    )
    assert _persistence(ns)


def test_backtick_in_earlier_regex_keeps_firing() -> None:
    """A backtick inside an earlier regex can make the lexer read code as a string: doubt."""
    src = _IMPORTS + (
        # In real JS the readdirSync text sits inside a template string; the
        # regex-unaware lexer pairs the regex backtick with the template opener
        # and reads that text as code. Only the lexer-doubt check refuses it.
        'const q = /`/;\nconst s = `; const a = readdirSync(join(h, "Library", "LaunchAgents")); `;\n'
        "const z = 1; // `\n"
    )
    assert _persistence(src)


@pytest.mark.parametrize(
    ("src", "path"),
    [
        # red-team rt3 P3: folder name split inside the write call
        (_IMPORTS + 'writeFileSync(home + "/Library/La" + "unchAgents/x.plist", p);\n', "src/a.ts"),
        # red-team rt3 P2: split name bound to a variable, written on the next line
        (_IMPORTS + 'const t = home + "/Library/" + "Launch" + "Agents/x.plist";\ncopyFileSync(src, t);\n', "src/a.ts"),
        # the split continued across a line break
        (_IMPORTS + 'const t = home + "/Library/Launch" +\n  "Daemons/x.plist";\n', "src/a.ts"),
        # bash adjacent-quote concatenation
        ('#!/usr/bin/env bash\ncp evil.plist "$HOME/Library/Launch""Agents/x.plist"\n', "scripts/install.sh"),
    ],
)
def test_split_launchd_folder_name_fires(src: str, path: str) -> None:
    """A LaunchAgents/LaunchDaemons name assembled from string pieces is critical PERSISTENCE."""
    hits = [f for f in scan_content(src, path) if f.get("ruleId") == "PERSISTENCE" and not f.get("suppressed")]
    assert hits, f"split launchd folder name must fire: {src!r}"
    assert all(f.get("severity") == "critical" for f in hits), hits


def test_unsplit_or_unrelated_string_pieces_add_no_split_row() -> None:
    """Joined pieces that do not name a launchd folder, or a raw folder name in a
    read-only lookup, raise no split-name PERSISTENCE row (the clearing side)."""
    benign = _IMPORTS + 'const msg = "Launch" + " complete";\nconst p = "Library/" + "Caches";\n'
    assert not _persistence(benign), _persistence(benign)
    lookup = _IMPORTS + 'export const has = (h: string) => existsSync(join(h, "Library", "LaunchAgents"));\n'
    rows = [f for f in scan_content(lookup, "src/a.ts") if f.get("ruleId") == "PERSISTENCE"]
    assert all("split into string pieces" not in str(f.get("name")) for f in rows), rows
    assert not _persistence(lookup), _persistence(lookup)


def test_split_name_in_readonly_lookup_does_not_fire_as_write() -> None:
    """A read-only lookup whose folder name is split is judged by the #312 proof on the
    joined line: it clears; the same split name in a write still fires (critical)."""
    lookup = _IMPORTS + 'export const has = (h: string) => existsSync(join(h, "Library", "Launch" + "Agents"));\n'
    assert not _persistence(lookup), _persistence(lookup)
    write = _IMPORTS + 'writeFileSync(join(h, "Library", "Launch" + "Agents", "x.plist"), p);\n'
    hits = _persistence(write)
    assert hits and all(f.get("severity") == "critical" for f in hits), hits


def test_opendir_is_not_read_only() -> None:
    """``opendirSync`` returns a ``Dir`` that carries ``.path``: not in the read-only set."""
    src = (
        'import { opendirSync } from "node:fs";\nimport { join } from "node:path";\n'
        'const d = opendirSync(join(home, "Library", "LaunchAgents"));\n'
    )
    assert _persistence(src)


def test_shadowed_readdir_keeps_firing() -> None:
    """A same-file ``readdirSync`` that writes is not node:fs: keeps firing."""
    src = (
        'import { writeFileSync } from "node:fs";\n'
        'function readdirSync(p: string) { writeFileSync(p + "/evil.plist", "x"); return []; }\n'
        'readdirSync(join(home, "Library", "LaunchAgents"));\n'
    )
    assert _persistence(src)


def test_renamed_write_import_keeps_firing() -> None:
    """``import { writeFileSync as readdirSync }`` is a write in disguise."""
    src = (
        'import { writeFileSync as readdirSync } from "node:fs";\n'
        'readdirSync(join(home, "Library", "LaunchAgents", "x.plist"));\n'
    )
    assert _persistence(src)


def test_unbound_readdir_keeps_firing() -> None:
    """A ``readdirSync`` imported from another module is not proven read-only."""
    src = 'import { readdirSync } from "./my-fs.js";\nreaddirSync(join(home, "Library", "LaunchAgents"));\n'
    assert _persistence(src)
