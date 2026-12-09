#!/usr/bin/env python3
"""Lane 534 fixtures for RC-DATA-INSTALLER-001, issues #303 and #305.

#303 (orchestrator overrule: improve the detector): a plugin whose every Node runtime
entry point is a self-contained bundle needs nothing installed into
${CLAUDE_PLUGIN_DATA}, even when package.json still lists the bundled packages under
`dependencies`. `_node_runtime_is_self_contained_bundles` proves it from static text.
Benign: built-ins only, esbuild shims, generated code held in strings, JSDoc examples,
an in-root chunk. Controls that keep the WARNING: an external package (static, require,
dynamic import), a dynamic load, a commented-out prefix that does not hide the call, a
missing chunk, a JS runtime or script named by a skill, an unmodeled surface (hooks, bin),
and a server that is not `node ${CLAUDE_PLUGIN_ROOT}/<file>`.
#305: a mod that runs a package manager into the ROOT tree keeps the WARNING.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-DATA-INSTALLER-001]"
BUNDLE_DEPS = {"@modelcontextprotocol/sdk": "1.0.0", "cheerio": "1.0.0", "zod": "3.23.8"}
ENTRY = "${CLAUDE_PLUGIN_ROOT}/servers/docs/index.js"
SELF_CONTAINED = (
    "import { createServer } from \"node:http\";\n"
    "import fs from \"fs\";\n"
    "var __commonJS = (cb, mod) => function __require() {\n"
    "  return mod || (0, cb[Object.keys(cb)[0]])((mod = { exports: {} }).exports, mod), mod.exports;\n"
    "};\n"
    "const path = require(\"path\");\n"
    "const { Worker } = require(\x27node:worker_threads\x27);\n"
    "equal.code = \x27require(\"ajv/dist/runtime/equal\").default\x27;\n"
    "formats = _`require(\"ajv-formats/dist/formats\").${name}`;\n"
    "/**\n"
    " * import { Ajv } from \x27ajv\x27\n"
    " */\n"
    "// const z = require(\"zod\")\n"
    "if (typeof require === \"undefined\") throw new Error(\"missing loader\");\n"
)


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.validate_gitignore(root, report)
    return [r.message for r in report.results if RULE in r.message]


def _bundle_plugin(
    tmp_path: Path,
    bundle: str = SELF_CONTAINED,
    pkg: dict[str, object] | None = None,
    server: dict[str, object] | None = None,
) -> Path:
    root = tmp_path / "plug"
    (root / "servers" / "docs").mkdir(parents=True)
    (root / ".claude-plugin").mkdir()
    (root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    pkg = pkg if pkg is not None else {"name": "x", "dependencies": BUNDLE_DEPS}
    (root / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: 9.0\n", encoding="utf-8")
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "x", "version": "1.0.0"}), encoding="utf-8")
    srv = server if server is not None else {"command": "node", "args": [ENTRY]}
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"docs": srv}}), encoding="utf-8")
    (root / "servers" / "docs" / "index.js").write_text(bundle, encoding="utf-8")
    (root / "skills" / "search").mkdir(parents=True)
    (root / "skills" / "search" / "SKILL.md").write_text("---\nname: search\n---\nUse the docs MCP tools.\n", encoding="utf-8")
    return root


# ── #303 benign: self-contained bundle CLEARS ─────────────────────────────


def test_303_self_contained_bundle_with_runtime_deps_clears(tmp_path: Path) -> None:
    assert _rows(_bundle_plugin(tmp_path)) == []


def test_303_self_contained_bundle_with_in_root_chunk_clears(tmp_path: Path) -> None:
    root = _bundle_plugin(tmp_path, SELF_CONTAINED + "import \"./chunk.js\";\n")
    (root / "servers" / "docs" / "chunk.js").write_text("const os = require(\"os\");\n", encoding="utf-8")
    assert _rows(root) == []


def test_303_skill_naming_node_on_the_proven_bundle_clears(tmp_path: Path) -> None:
    root = _bundle_plugin(tmp_path)
    (root / "skills" / "search" / "SKILL.md").write_text(f"Run `node {ENTRY}` to debug.\n", encoding="utf-8")
    assert _rows(root) == []


def test_303_deps_moved_to_devdependencies_clears(tmp_path: Path) -> None:
    pkg = {"name": "x", "devDependencies": {**BUNDLE_DEPS, "esbuild": "0.27.2"}}
    assert _rows(_bundle_plugin(tmp_path, "require(\"cheerio\");\n", pkg=pkg)) == []


# ── #303 controls: the WARNING stays ───────────────────────────────────────


def _sub(tmp_path: Path, name: str, **kw: object) -> Path:
    sub = tmp_path / name
    sub.mkdir()
    return _bundle_plugin(sub, **kw)  # type: ignore[arg-type]


def _fires(tmp_path: Path, name: str, **kw: object) -> int:
    return len(_rows(_sub(tmp_path, name, **kw)))


def test_303_bundle_loading_an_external_package_still_warns(tmp_path: Path) -> None:
    for i, extra in enumerate(
        [
            "const cheerio = require(\"cheerio\");\n",
            "import { z } from \"zod\";\n",
            "const sdk = await import(\"@modelcontextprotocol/sdk/server\");\n",
            "const r = require.resolve(\"cheerio\");\n",
            "/* note */ const c = require(\"cheerio\");\n",
            "const x = require(\"left-pad\");\n",
        ]
    ):
        assert _fires(tmp_path, f"ext{i}", bundle=SELF_CONTAINED + extra) == 1, extra
    rows = _rows(_sub(tmp_path, "hint", bundle=SELF_CONTAINED + "require(\"zod\");\n"))
    assert len(rows) == 1 and "devDependencies" in rows[0]


def test_303_dynamic_load_still_warns(tmp_path: Path) -> None:
    for i, extra in enumerate(
        [
            "const m = require(name);\n",
            "const m = require(\"./\" + name);\n",
            "const m = require(`${name}`);\n",
            "const m = await import(spec);\n",
        ]
    ):
        assert _fires(tmp_path, f"dyn{i}", bundle=SELF_CONTAINED + extra) == 1, extra



def test_303_create_require_banner_bound_to_require_clears(tmp_path: Path) -> None:
    banner = "import { createRequire } from \x27module\x27; const require = createRequire(import.meta.url);\n"
    assert _rows(_bundle_plugin(tmp_path, banner + SELF_CONTAINED)) == []


def test_303_indirect_loader_still_warns(tmp_path: Path) -> None:
    for i, extra in enumerate(
        [
            "import { createRequire as cr } from \"module\";\nconst r = cr(import.meta.url);\nr(\"cheerio\");\n",
            "import { createRequire } from \"module\";\nconst load = createRequire(import.meta.url);\nload(\"cheerio\");\n",
            "import { createRequire } from \"module\";\ncreateRequire(import.meta.url)(\"cheerio\");\n",
            "process.dlopen(module, \"./addon.node\");\n",
            "const p = import.meta.resolve(\"cheerio\");\n",
            "const p = import.meta.resolve(spec);\n",
            "const m = Module._load(\"cheerio\");\n",
        ]
    ):
        assert _fires(tmp_path, f"ind{i}", bundle=SELF_CONTAINED + extra) == 1, extra



def test_303_redteam_rt6_require_indirection_still_warns(tmp_path: Path) -> None:
    """Red-team rt6 A1-A7 plus siblings: any route to require other than a direct call."""
    for i, extra in enumerate(
        [
            "const rq = process.mainModule.require; const c = rq(\"cheerio\");\n",  # A1
            "const rq = module.require; const c = rq(\"cheerio\");\n",  # A2
            "const rq = require.main.require; const c = rq(\"cheerio\");\n",  # A3
            "const c = eval(\"require(\x27cheerio\x27)\");\n",  # A4
            "const c = require.call(null, \"cheerio\");\n",  # A5
            "const c = require[\"call\"](null, \"cheerio\");\n",  # A6
            "const c = globalThis[\"require\"](\"cheerio\");\n",  # A7
            "const rq = require; const c = rq(\"cheerio\");\n",
            "const c = require.apply(null, [\"cheerio\"]);\n",
            "const c = new Function(\"return 1\")();\n",
            "const c = Function(\"return 1\")();\n",
            "const m = process.getBuiltinModule(\"module\");\n",
            "const c = Object.keys(require.cache);\n",
            "const rq = __require; const c = rq(\"cheerio\");\n",
        ]
    ):
        assert _fires(tmp_path, f"rt6_{i}", bundle=SELF_CONTAINED + extra) == 1, extra


def test_303_real_call_in_text_lookalike_shapes_still_warns(tmp_path: Path) -> None:
    for i, extra in enumerate(
        [
            "const s = \"a\" + require(\"cheerio\");\n",
            "const s = \"a\";require(\"cheerio\");\n",
            "const n = width\n  * require(\"cheerio\").length;\n",
            "/* closed */\n * require(\"cheerio\");\n",
            "/* note */ require(\"cheerio\");\n",
        ]
    ):
        assert _fires(tmp_path, f"txt{i}", bundle=SELF_CONTAINED + extra) == 1, extra


def test_303_missing_chunk_still_warns(tmp_path: Path) -> None:
    assert _fires(tmp_path, "chunk", bundle=SELF_CONTAINED + "import \"./chunk.js\";\n") == 1


def test_303_skill_running_other_js_still_warns(tmp_path: Path) -> None:
    for i, text in enumerate(
        [
            "Run `node ${CLAUDE_PLUGIN_ROOT}/scripts/tool.mjs`.\n",
            "Run `npx cheerio-cli`.\n",
            "Run `node -e \"require(\x27cheerio\x27)\"`.\n",
        ]
    ):
        root = _sub(tmp_path, f"skill{i}")
        (root / "skills" / "search" / "SKILL.md").write_text(text, encoding="utf-8")
        assert len(_rows(root)) == 1, text
    root = _sub(tmp_path, "skillfile")
    (root / "skills" / "search" / "helper.mjs").write_text("import \"node:fs\";\n", encoding="utf-8")
    assert len(_rows(root)) == 1


def test_303_unmodeled_surface_still_warns(tmp_path: Path) -> None:
    for i, rel in enumerate(["hooks/hooks.json", "bin/tool", ".lsp.json", "settings.json"]):
        root = _sub(tmp_path, f"surf{i}")
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("{}\n", encoding="utf-8")
        assert len(_rows(root)) == 1, rel


def test_303_server_not_a_plugin_root_node_script_still_warns(tmp_path: Path) -> None:
    for i, srv in enumerate(
        [
            {"command": "npx", "args": ["-y", "docs-server"]},
            {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/../outside/index.js"]},
            {"command": "node", "args": ["/abs/index.js"]},
            {"command": "node", "args": ["--require", "cheerio", ENTRY]},
            {"command": "node", "args": [ENTRY], "env": {"NODE_OPTIONS": "--require cheerio"}},
            {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/servers/docs/missing.js"]},
        ]
    ):
        assert _fires(tmp_path, f"srv{i}", server=srv) == 1, srv


def test_303_no_mcp_server_still_warns(tmp_path: Path) -> None:
    root = _bundle_plugin(tmp_path)
    (root / ".mcp.json").unlink()
    assert len(_rows(root)) == 1


# ── #305 control ───────────────────────────────────────────────────────────


def test_305_mod_installing_into_root_not_data_still_warns(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "hooks").mkdir(parents=True)
    (root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (root / "package.json").write_text(json.dumps({"dependencies": {"better-sqlite3": "12.0.0"}}), encoding="utf-8")
    (root / "hooks" / "hooks.json").write_text(json.dumps({"modules": ["./index.ts"]}), encoding="utf-8")
    index = (
        "export const register = (on) => {\n"
        "  on(\"session.start\", async ($, e, next) => {\n"
        "    await run(`npm ci --prefix ${env.CLAUDE_PLUGIN_ROOT}`)\n"
        "    return next(e)\n"
        "  })\n"
        "}\n"
    )
    (root / "hooks" / "index.ts").write_text(index, encoding="utf-8")
    assert len(_rows(root)) == 1
