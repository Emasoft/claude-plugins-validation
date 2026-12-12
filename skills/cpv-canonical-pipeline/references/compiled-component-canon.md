# Compiled-component canon (src/ tracked, bin/ built, regenerable content untracked)

## Table of Contents

- [Overview](#overview)
- [The canon shape — src/ builds into bin/ per platform×arch + a dispatcher](#the-canon-shape--src-builds-into-bin-per-platformarch--a-dispatcher)
- [What must NOT be tracked](#what-must-not-be-tracked)
- [Git submodules](#git-submodules)
- [The findings](#the-findings)
- [Retired in the 2026-11-28 src/ ruling](#retired-in-the-2026-11-28-src-ruling)
- [The generated publish.py build gates (G2e / G2f)](#the-generated-publishpy-build-gates-g2e--g2f)

## Overview

Owner ruling, 2026-11-28 (TRDD-NFKQ65E1), verbatim:

> "the src folder must contain (that is: git track) the sources that when compiled will build into the bin folder the binaries that are shipped with the plugin. but nothing else that can be downloaded (like libs, dependencies, etc.) again or regenerated when building. you must build the src into bin, so the plugin ships with the binaries already built for all platforms, but you must not ship (that is: not git track) the libs/deps/intermediates that are regenerable/redownloadable."

A plugin that ships a compiled (non-script) component — Rust, Go, C, C++, C#,
Swift, Zig, and the like — therefore tracks THREE things and only those:

1. `src/` — the compile source that builds the shipped binaries.
2. `bin/` — the binaries built from `src/`, for ALL platforms×arches, plus a
   platform dispatcher.
3. Lockfiles a reproducible build needs (`Cargo.lock`, `go.sum`, ...).

Everything a package manager or the build can recreate (dependency trees,
virtualenvs, caches, compile intermediates, build directories) is NOT tracked.

CPV enforces both halves with findings emitted by
`validate_plugin.py::validate_cross_platform`.

This replaces the v5.0.0 "ship-only-binary" canon, which said the opposite
(compile source must not ship; move it to a separate repository). That canon is
retired — see [Retired in the 2026-11-28 src/ ruling](#retired-in-the-2026-11-28-src-ruling).

## The canon shape — src/ builds into bin/ per platform×arch + a dispatcher

The tracked plugin carries:

- `src/` — the compile source (and its build manifest: `Cargo.toml`, `go.mod`,
  build scripts), in the same repository as the plugin.
- `bin/<name>-<os>-<arch>` — one prebuilt binary per supported target
  (e.g. `bin/mytool-darwin-arm64`, `bin/mytool-linux-amd64`,
  `bin/mytool-windows-amd64.exe`), built from `src/`.
- A platform dispatcher — a small script that resolves
  `$CLAUDE_PLUGIN_ROOT/bin/<name>-<os>-<arch>` at runtime and fail-safes
  with a clear error on an unsupported platform.

The plugin runs from `bin/` alone: the user needs no toolchain. `src/` ships
too (every tracked byte does), which is what makes the binaries reviewable and
rebuildable. The per-platform coverage check in `validate_cross_platform`
(WARNING: "Compiled binaries missing for: ...") keeps `bin/` honest about
covering the recommended platforms.

The release flow that builds `src/` into `bin/` for every platform and commits
the result BEFORE the version tag is cut is an OPEN GAP in the generated
`publish.py` (TRDD-P9OOYGW7). Today the generated `release-binaries.yml`
compiles the in-repo `src/` for each target and uploads the artifacts to the
GitHub release; it does not commit them. Until TRDD-P9OOYGW7 lands, build the
platform binaries into `bin/` and commit them with the version bump yourself.

## What must NOT be tracked

Dependencies, caches and intermediates are regenerable, so they must not be
git-tracked (and therefore not shipped). `RC-TRACKED-REGENERABLE` reports, at
any depth:

- `node_modules/`, `.venv/`, `__pycache__/`, tool caches, `.tox/`, `.gradle/`,
  `Pods/`;
- `venv/` that carries `pyvenv.cfg` (or `bin/activate`);
- `target/` beside a `Cargo.toml` or `pom.xml`;
- `vendor/` beside `go.mod`, `composer.json` or `Gemfile`;
- `.build/` beside `Package.swift`;
- stray `.pyc` / `.pyo` / `.o` / `.obj` / `.a` / `.lib` / `.class` files outside
  the top-level `bin/`.

Build output directories (`dist/`, `build/`, `out/`, a declared `outDir`) are
handled by `RC-BUILD-OUTPUT-SHIPS-SOURCE`; output inside the top-level `bin/`
beside its `src/` source is the required shape and is never reported.

The generated `.gitignore` keeps `src/`, `bin/` and `Cargo.lock` tracked
(`!bin/**/*.so` re-includes built shared libraries) and ignores the
regenerable directories above.

## Git submodules

A git submodule keeps nothing out of an install.
**Claude Code recursively fetches git-submodule CONTENT on install** — verified
empirically on the reference plugin perfect-skill-suggester (PSS) 3.10.8: its
installed `rust/` submodule shipped 1.7 MB of Rust source (8 `.rs` files, 3
`Cargo.toml`, `Cargo.lock`) into the plugin cache. The submodule is a bare
pointer in the source repo, yet the installed plugin carried the full
checked-out content.

The retired canon read that fact as a reason to forbid source submodules. The
src/ ruling reads it the other way: a `src/` submodule holding the plugin's own
sources does ship tracked source, so it draws no finding, and a `.gitmodules`
entry counts as source present for `RC-BIN-WITHOUT-SRC`. What a submodule must
not carry is a redownloadable library or dependency (the ruling's "libs,
dependencies"); CPV cannot tell a third-party library from the plugin's own
source by path, so it reports no submodule finding and leaves that judgement to
the author.

## The findings

Emitted by `validate_plugin.py::validate_cross_platform`, with the attestation
rules from `cpv_binary_attestation.py` and the ship checks from
`cpv_ship_canon.py`. All are publish-blocking MAJOR unless stated; none can be
relaxed by a manifest key.

| Identifier | Severity | Trigger |
|---|---|---|
| `RC-TRACKED-REGENERABLE` | MAJOR | A dependency directory, cache or compile intermediate is git-tracked (list above). One finding per directory instance with a file count. Remedy: `git rm -r --cached <dir>` and add it to `.gitignore`. |
| `RC-BIN-WITHOUT-SRC` | MAJOR | Compiled binaries ship in the top-level `bin/` and no compile source is tracked anywhere (a `.gitmodules` entry counts as source present). Remedy: commit the source under `src/`; for a source extracted under the retired canon, `cpv_strip_dev --restore` brings it back. |
| `RC-SRC-OUTSIDE-SRC` | WARNING | Compiled binaries ship in `bin/` and compile source is tracked, but none of it under `src/`. Remedy: move the source under `src/`. |
| `RC-BUILD-OUTPUT-SHIPS-SOURCE` | MAJOR | Build output (`dist/`, `build/`, `out/`, a declared `outDir`) is committed outside the top-level `bin/` beside its generating source. Remedy: build into `bin/`; untrack and gitignore the build directory. |
| `RC-ATTEST-MISSING` | MAJOR | A binary in `bin/` has no `cpv.attest[]` record (also `-MISMATCH`, `-ORPHAN`, `-MALFORMED`, `-UNREADABLE`). Run `cpv-remote-validate attest --emit .`. `src/` and `bin/` live in the same repository, so `source_commit` points into it. |
| `RC-BINARY-NO-LICENCE` | MAJOR | Compiled artifacts ship with no `LICENSE` / `LICENCE` / `COPYING` / `NOTICE` at the plugin root or in `bin/`. |
| `RC-EXTRACT-ROT`, `RC-EXTRACT-MALFORMED` | MAJOR | A `cpv.strip.extract[]` record is malformed, or (with the opt-in network probe) its pinned commit no longer resolves. |
| `RC-EXTRACT-COMPILE-SOURCE` | MAJOR | A `cpv.strip.extract[]` record points at compile source (`src/` or a compile-source directory). Compile source must stay tracked under `src/`; an extract record is only for dev parts (`tests/`, `design/`, `git-hooks/`). Remedy: `cpv_strip_dev --restore`, then drop the record. |
| `RC-EXTRACT-UNVERIFIED` | INFO | The extract records were not contacted (offline scan). Reported so that "could not check" never reads as "checked". |
| `RC-MIXED-COMPILED` | INFO | A script-primary plugin (pipeline profile `standard`) that ALSO ships a compiled component. Informational: its build is covered by the checks above and the generated `publish.py` G2e gate regardless of profile. |

The strip-dev engine (`${CLAUDE_PLUGIN_ROOT}/scripts/cpv_strip_dev.py`) refuses to strip compile
source in the first place; dev-part stripping of `tests/`, `design/` and
`git-hooks/` is unchanged.

**Why this matters:** the two halves are one rule. `RC-TRACKED-REGENERABLE`
catches the surplus (things the build can recreate); `RC-BIN-WITHOUT-SRC` and
`RC-SRC-OUTSIDE-SRC` catch the deficit (binaries nothing tracked can rebuild —
the shape plugins migrated under the retired canon now have). Attestation
stays because CPV's five scanners cannot read native code, so the
`cpv.attest[]` record IS the audit trail tying shipped bytes to a source commit.

## Retired in the 2026-11-28 src/ ruling

Historical note; none of these identifiers is emitted any more.

- `cpv.canon` (`none` / `ship-only-binary`) is an INERT key: it draws the
  inert-key warning and relaxes nothing. `RC-SHIP-BINARY-ONLY-OPTOUT` and
  `RC-SHIP-BINARY-ONLY-DECLARED` are gone with it.
- `RC-SHIP-BINARY-ONLY`, `RC-SHIP-BINARY-ONLY-STRICT` and `RC-SUBMODULE-SHIPS`
  (compile source or a submodule in the plugin tree is a violation) are gone.
  The attestation, extract-record and licence findings that the STRICT branch
  made MAJOR stay MAJOR for every plugin.
- `RC-PLATFORM-BLOAT` and `RC-PLATFORM-DELIVERY-OK` (all-platform `bin/` is
  bloat; prefer fetch-on-install) are gone with `cpv_platform_delivery.py`. The
  ruling REQUIRES binaries for all platforms in `bin/`.
- The premise "Claude Code never clones submodules, so a submodule is
  already separated" was false: it clones them recursively and the content
  ships.
- The two "compliant source-hosting options" (a separate PUBLIC source repo
  cloned in CI; a binary-carrier plugin) are no longer the canon. The source is
  in `src/` of the plugin repository.

## The generated publish.py build gates (G2e / G2f)

> **Where the canon actually lives — read this before diffing anything.**
> A plugin's canonical `publish.py` is the output of **`gen_publish_py()` in
> `${CLAUDE_PLUGIN_ROOT}/scripts/generate_plugin_repo.py`**. That function is the canon; the gates
> below exist only there.
>
> **`<cpv>/scripts/publish.py` is CPV's OWN release pipeline, not a template.**
> Diffing your plugin's `publish.py` against it is the natural move and it is
> wrong: you will find zero build gates and a large apparent gap (one report
> measured 1805 vs 3236 lines with 40+ functions seemingly "missing"), which
> reads as catastrophic drift and invites a destructive wholesale port. To see
> the real canon for your plugin, generate it:
>
> ```bash
> uvx --python '>=3.12' --with pyyaml --with pathspec python -I - "${CLAUDE_PLUGIN_ROOT}" > /tmp/canon-publish.py <<'PY'
> import sys; sys.path.insert(0, sys.argv[1] + "/scripts")
> import generate_plugin_repo as g
> print(g.gen_publish_py(g.PluginParams(name='<your-plugin>', description='x',
>     author='x', author_email='x@example.com'), profile='<your-profile>'))
> PY
> diff /tmp/canon-publish.py scripts/publish.py
> ```
>
> And determine your PROFILE first — `gen_publish_py` is profile-aware, so a
> diff taken against the wrong profile is meaningless. See
> "Profile-aware" in `cpv-canonical-pipeline/SKILL.md`.

The canonical pipeline's generated `publish.py` carries per-plugin,
self-detecting build gates that run before the release is cut:

- **G2e — compiled build gate** (table-driven, self-detecting per language):
  Rust (`clippy` with `-D warnings` + test), Go (vet + build + test), .NET
  (`dotnet build`), Swift (`swift build`), Zig (`zig build`). C/C++ is
  detect-and-note (no false-block-safe universal local build command — CI's
  controlled toolchain builds it; the source stays git-tracked under `src/` and
  the binaries for all platforms are built into `bin/`). Each gate self-detects
  its manifest, degrades to a WARNING when the toolchain is absent (never a
  false block), and blocks on a real failure.
- **G2f — shell gate:** `shellcheck` over `*.sh` / `*.bash`.

**Why this matters:** the compiled component must build clean (lints + tests)
before it ships as a binary. G2e/G2f enforce that locally at the pre-push
gate, so a real clippy defect or shell bug can never ship inside the binary —
independent of the plugin's pipeline profile.

Open gap (TRDD-P9OOYGW7): the generated `publish.py` does not yet build `bin/`
for all platforms and commit it before the tag.
