# Per-platform delivery (all platforms built into bin/)

## Table of Contents

- [Overview](#overview)
- [What the ruling requires](#what-the-ruling-requires)
- [The measurement that started this (historical)](#the-measurement-that-started-this-historical)
- [The coverage check](#the-coverage-check)
- [Fetch-on-install installers](#fetch-on-install-installers)
- [A download must be verified](#a-download-must-be-verified)
- [Retired findings](#retired-findings)

## Overview

[compiled-component-canon.md](compiled-component-canon.md) governs WHAT is
tracked (`src/`, the binaries built from it in `bin/`, nothing regenerable).
This document covers HOW the binaries reach the user and what CPV checks about
it.

Owner ruling, 2026-11-28 (TRDD-NFKQ65E1), verbatim:

> "the src folder must contain (that is: git track) the sources that when compiled will build into the bin folder the binaries that are shipped with the plugin. but nothing else that can be downloaded (like libs, dependencies, etc.) again or regenerated when building. you must build the src into bin, so the plugin ships with the binaries already built for all platforms, but you must not ship (that is: not git track) the libs/deps/intermediates that are regenerable/redownloadable."

## What the ruling requires

The plugin ships with the binaries already built for all platforms: one
`bin/<name>-<os>-<arch>` artifact per supported target plus a dispatcher, all
git-tracked, all built from the tracked `src/`.

```text
src/                         # tracked compile source
bin/
  mytool                     # dispatcher: resolve host triple -> exec
  mytool-darwin-arm64
  mytool-darwin-x86_64
  mytool-linux-arm64
  mytool-linux-x86_64
  mytool-windows-x86_64.exe
```

Properties:

- **Works offline.** Everything needed is in the installed tree; no network,
  no egress allowlist, no release availability at install time.
- **Reviewable in place.** The bytes are committed, so they can be hashed,
  pinned and attested (`cpv.attest[]`), and the source that built them is
  tracked beside them under `src/`.
- **Every user carries every platform.** That cost is accepted by the ruling;
  CPV no longer reports it (see [Retired findings](#retired-findings)).

The generated `release-binaries.yml` compiles the in-repo `src/` for every
target. The step that builds the platform binaries into `bin/` and commits them
before the version tag is cut is not yet generated into `publish.py`
(TRDD-P9OOYGW7); until it is, commit the built binaries with the version bump.

## The measurement that started this (historical)

Issue #185 §1, measured on a real install of `perfect-skill-suggester` 3.10.10
on a `Darwin/arm64` host:

| Component | Size | Share |
| --- | --- | --- |
| Total install | 160 MB | 100% |
| `bin/` (11 binaries + 1 dispatcher) | 154 MB | 96% |
| `rust/` compile source | 1.7 MB | 1.06% |

That host can execute two of the eleven binaries — 28.2 MB; 125.8 MB (79%) is
native code that machine can never run. The retired canon drew the conclusion
"prefer fetch-on-install". The owner ruling drew the opposite one: the plugin
ships the built binaries for all platforms. The number stays as a record of
what that costs, not as a finding.

## The coverage check

`validate_plugin.py::validate_cross_platform` detects the platform of each
compiled binary from its name (`darwin`/`macos`, `linux`, `windows` / `.exe`,
`.dylib`, `.so`) and:

- INFO — "Found N compiled binary file(s) for M tool(s)";
- WARNING — "Compiled binaries missing for: <platforms>": some of the
  recommended platforms have no binary;
- WARNING — binaries whose names carry no platform identifier: use
  `tool-darwin-arm64`, `tool-linux-amd64`, `tool-windows-amd64.exe`;
- PASS — "Compiled binaries cover recommended platforms".

`RC-BIN-WITHOUT-SRC` (MAJOR) and `RC-SRC-OUTSIDE-SRC` (WARNING) check the other
side: binaries in the top-level `bin/` need their compile source tracked under
`src/`.

## Fetch-on-install installers

CPV still recognises a checksum-verified release-asset installer
(`validate_plugin._has_release_asset_installer`: a release-asset download AND a
sha256 verification step in the SAME installer script). Today that recognition
demotes the "users will need to compile" WARNING to INFO. The owner has not
ruled whether a plugin that tracks a small dispatcher and no binaries in `bin/`
and fetches them at install time satisfies "ships with the binaries already
built for all platforms"; this document neither recommends nor forbids it. The
ruling's wording points to committed binaries, and committed binaries are the
shape every other rule here is written for.

## A download must be verified

Whatever the delivery shape, a download without a checksum check is the one
shape this document rejects. An UNVERIFIED download replaces an artifact anyone
can hash and pin with one fetched at install time from a mutable remote:

- the bytes that execute are whatever the remote served at that moment;
- nothing ties them to any review, any digest, or any source revision;
- a compromised release, a hijacked host, or an intercepted connection
  substitutes code silently, on every install, with no local trace;
- attestation becomes meaningless — there is no recorded digest to attest to.

If a checksum cannot be verified for some reason, commit the binaries into
`bin/` instead — do not ship the fetch.

## Retired findings

`RC-PLATFORM-BLOAT` (WARNING: bin/ ships 3+ platform variants and more than
half the bytes cannot run on the scanning host) and `RC-PLATFORM-DELIVERY-OK`
(INFO: checksum-verified fetch-on-install shape) were emitted by
`scripts/cpv_platform_delivery.py` under the retired ship-only-binary canon.
Both are gone and the module is removed: an all-platform `bin/` is the required
shape, not bloat.
