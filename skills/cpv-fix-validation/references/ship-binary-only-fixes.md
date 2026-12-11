# src/ canon fixes (RC-TRACKED-REGENERABLE, RC-BIN-WITHOUT-SRC, RC-SRC-OUTSIDE-SRC family)

> The old ship-only-binary canon (`RC-SHIP-BINARY-ONLY`, `-STRICT`, `-OPTOUT`,
> `-DECLARED`, `RC-SUBMODULE-SHIPS`, `cpv.canon`) is RETIRED (owner src/ ruling
> 2026-11-28, TRDD-NFKQ65E1). This file keeps its name because other docs link
> to it; its content is now the fixes for the replacement rules.

## Table of Contents

- [Overview](#overview)
- [RC-TRACKED-REGENERABLE — a dependency, cache or intermediate is tracked](#rc-tracked-regenerable--a-dependency-cache-or-intermediate-is-tracked)
- [RC-BIN-WITHOUT-SRC — binaries ship, their source does not](#rc-bin-without-src--binaries-ship-their-source-does-not)
- [RC-SRC-OUTSIDE-SRC — the source is tracked, but not under src/](#rc-src-outside-src--the-source-is-tracked-but-not-under-src)
- [RC-BUILD-OUTPUT-SHIPS-SOURCE — build output committed outside bin/](#rc-build-output-ships-source--build-output-committed-outside-bin)
- [RC-EXTRACT-COMPILE-SOURCE — an extract record points at compile source](#rc-extract-compile-source--an-extract-record-points-at-compile-source)
- [RC-MIXED-COMPILED — informational, no action](#rc-mixed-compiled--informational-no-action)

## Checklist

- [ ] Identify the RC-* rule from the validation message
- [ ] Confirm the plugin ships a compiled (non-script) component
- [ ] Apply the fix from the matching section below (untrack the regenerable content, or track the source under `src/`)
- [ ] Re-run `validate_plugin.py --strict` to confirm
- [ ] Read the canon reference: `skills/cpv-canonical-pipeline/references/compiled-component-canon.md`

## Overview

Owner ruling, 2026-11-28 (verbatim): "the src folder must contain (that is: git track) the sources that when compiled will build into the bin folder the binaries that are shipped with the plugin. but nothing else that can be downloaded (like libs, dependencies, etc.) again or regenerated when building. you must build the src into bin, so the plugin ships with the binaries already built for all platforms, but you must not ship (that is: not git track) the libs/deps/intermediates that are regenerable/redownloadable."

A compiled-component plugin tracks `src/` (the compile source), `bin/` (the
binaries built from it, for all platforms, plus a dispatcher) and its lockfiles,
and nothing a package manager or the build can recreate. These findings come
from `validate_plugin.py::validate_cross_platform`. The full rationale is in the
canon reference above. No manifest key relaxes any of them.

The release flow that builds `bin/` for all platforms and commits it before the
version tag is an open gap in the generated `publish.py` (TRDD-P9OOYGW7): until
it lands, build the binaries from `src/` into `bin/` and commit them with the
version bump.

## RC-TRACKED-REGENERABLE — a dependency, cache or intermediate is tracked

| Field | Value |
|---|---|
| **Severity** | MAJOR (publish-blocking) |
| **Validator** | `validate_plugin.py` (`validate_cross_platform`), via `cpv_ship_canon.verify_tracked_regenerable` |
| **Triggered by** | A git-tracked `node_modules/`, `.venv/`, `__pycache__/`, tool cache, `.tox/`, `.gradle/`, `Pods/`; `venv/` with `pyvenv.cfg`; `target/` beside `Cargo.toml` / `pom.xml`; `vendor/` beside `go.mod` / `composer.json` / `Gemfile`; `.build/` beside `Package.swift`; or stray `.pyc` / `.pyo` / `.o` / `.obj` / `.a` / `.lib` / `.class` files outside the top-level `bin/` |
| **Why it matters** | Every tracked byte ships to every user. A dependency tree or compile intermediate is regenerable and redownloadable, so it is dead weight and an unreviewed attack surface |

### Fix

1. Untrack it, keeping the files on disk: `git rm -r --cached <directory>` (the
   finding names the directory and an example file).
2. Add the directory to `.gitignore` (the generated `.gitignore` already lists
   them) and commit both changes.
3. Do NOT untrack `src/`, `bin/` or a lockfile such as `Cargo.lock`: those are
   what the canon tracks. If a built shared library under `bin/` is hidden by a
   `*.so` ignore pattern, re-include it with `!bin/**/*.so`.
4. A `.gitmodules` submodule that holds a redownloadable library or dependency
   should be removed; CPV reports no finding for it, so this one is the
   author's judgement (see the canon reference, "Git submodules").

## RC-BIN-WITHOUT-SRC — binaries ship, their source does not

| Field | Value |
|---|---|
| **Severity** | MAJOR (publish-blocking) |
| **Validator** | `validate_plugin.py` (`validate_cross_platform`), via `cpv_ship_canon.verify_bin_has_source` |
| **Triggered by** | Compiled binaries (ELF / Mach-O / PE magic, or a compiled suffix) are shipped in the top-level `bin/`, and no compile source is tracked anywhere. A `.gitmodules` entry counts as source present |
| **Why it matters** | A binary nothing tracked can rebuild cannot be reviewed or reproduced; this is the shape plugins migrated under the retired canon now have |

### Fix

1. Commit the source that builds `bin/` under `src/`.
2. If the source was extracted by the retired canon (a `cpv.strip.extract[]`
   record in `plugin.json`), bring it back with
   `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/cpv_strip_dev.py" <plugin> --restore`, commit it under
   `src/`, and drop the record from `cpv.strip.extract[]`.
3. Record the build in `cpv.attest[]` (`cpv-remote-validate attest --emit .`);
   `source_commit` now points into the same repository.

## RC-SRC-OUTSIDE-SRC — the source is tracked, but not under src/

| Field | Value |
|---|---|
| **Severity** | WARNING |
| **Validator** | `validate_plugin.py` (`validate_cross_platform`), via `cpv_ship_canon.verify_bin_has_source` |
| **Triggered by** | Compiled binaries ship in the top-level `bin/` and compile source is tracked, but none of it under `src/` |
| **Why it matters** | The ruling places the sources that build `bin/` under `src/`, so tooling and reviewers find them in one place |

### Fix

Move the source (and its build manifest, `Cargo.toml` / `go.mod` / build
scripts) under `src/` with `git mv`, update the build paths, and rebuild `bin/`.

## RC-BUILD-OUTPUT-SHIPS-SOURCE — build output committed outside bin/

| Field | Value |
|---|---|
| **Severity** | MAJOR (publish-blocking) |
| **Validator** | `validate_plugin.py` (`validate_cross_platform`), via `cpv_ship_canon.verify_build_roles` |
| **Triggered by** | Build output (`dist/`, `build/`, `out/`, `target/` or a declared `outDir`) is committed beside its generating source. Output in the top-level `bin/` beside `src/` is the required shape and never fires; a build directory nested in `bin/` (e.g. `bin/dist/`) still does |
| **Why it matters** | A build directory is a regenerable intermediate; only the built output in `bin/` ships |

### Fix

1. Build the source into the top-level `bin/` (change the build's output
   directory).
2. `git rm -r --cached <output-dir>` and add the directory to `.gitignore`.

## RC-EXTRACT-COMPILE-SOURCE — an extract record points at compile source

| Field | Value |
|---|---|
| **Severity** | MAJOR (publish-blocking) |
| **Validator** | `validate_plugin.py` (`validate_cross_platform`), via `cpv_ship_canon.verify_extract_records` |
| **Triggered by** | A `cpv.strip.extract[]` record in `plugin.json` whose `path` is `src`, under `src/`, or a compile-source directory |
| **Why it matters** | Compile source must stay git-tracked under `src/`. Extract records are only for dev parts (`tests/`, `design/`, `git-hooks/`) |

### Fix

1. `uvx --python '>=3.12' --with pyyaml --with pathspec python "${CLAUDE_PLUGIN_ROOT}/scripts/cpv_strip_dev.py" <plugin> --restore` re-clones the
   extracted source at its pinned sha as plain files.
2. Commit the restored source under `src/` and remove the record from
   `cpv.strip.extract[]`.

## RC-MIXED-COMPILED — informational, no action

| Field | Value |
|---|---|
| **Severity** | INFO (non-blocking) |
| **Validator** | `validate_plugin.py` (`validate_cross_platform`) |
| **Triggered by** | A script-primary plugin (pipeline profile `standard`) that also ships a compiled component |
| **Why it matters** | Purely informational — it confirms CPV recognized the mixed-language shape and that the compiled part is already covered |

### Fix

No action required. The compiled build is gated by the checks above and the
generated `publish.py` G2e build gate regardless of profile — no separate
compiled pipeline profile is needed. If one of the findings above also fired,
act on that; `RC-MIXED-COMPILED` alone needs nothing.
