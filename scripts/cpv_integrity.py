#!/usr/bin/env python3
"""DEPRECATED — renamed to scripts/_plugin_verify_hashes.py in v2.51.0.

Compat shim — STILL SHIPPED at v2.105.0; removal originally planned for
v2.53.0 was deferred and has not yet happened. See TRDD-bbff5bc5
(publish.py auth standard). Re-exports every public name from
`_plugin_verify_hashes`.

This module is a thin re-export shim that forwards every public name
to `_plugin_verify_hashes`. A one-shot DeprecationWarning is emitted
on first import per process.

Why a shim instead of a hard redirect: external tooling (e.g. tests
using `subprocess.run([..., "scripts/cpv_integrity.py"])` or imports
written before the rename landed) keeps working, giving downstream
code time to migrate before the eventual removal.
"""

from __future__ import annotations

import os
import sys
import warnings as _w

# #256: never read or write bytecode in a process that runs the integrity check. A
# __pycache__/*.pyc whose header matches the verified .py is loaded INSTEAD of it, so a
# planted pyc runs unverified code while verify_self_integrity() passes (and a pyc for the
# verifier itself makes the check pass for a tampered source). This block must stay inline
# and run before the first CPV import: a shared helper would itself be loaded from a pyc.
# Pointing the prefix at this file (an existing regular file, absolute so a changed working
# directory cannot matter) makes every cache read fail with OSError, so every module is
# compiled from source; no trusted cache directory is introduced. The environment copies
# reach child interpreters. Gated so that tests importing this module leave their own
# process untouched.
if __name__ in ("__main__", "__mp_main__"):
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.path.abspath(__file__)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PYTHONPYCACHEPREFIX"] = os.path.abspath(__file__)

_w.warn(
    "scripts/cpv_integrity.py is renamed to scripts/_plugin_verify_hashes.py "
    "(TRDD-bbff5bc5). Update your import to `from _plugin_verify_hashes "
    "import …` — the legacy name is deprecated and will be removed in a "
    "future release (removal originally planned for v2.53.0 was deferred).",
    DeprecationWarning,
    stacklevel=2,
)

from _plugin_verify_hashes import (  # noqa: F401,E402  (re-export)
    CACHE_DIR,
    CACHE_TTL,
    HTTP_TIMEOUT_SEC,
    MANIFEST_FILE,
    REPO_NAME,
    REPO_OWNER,
    REPO_RAW_MAIN_URL,
    REPO_RAW_TAG_URL,
    USER_AGENT,
    fetch_canonical_manifest,
    main,
    verify_self_integrity,
)

# Explicit re-export list — silences Pyright "not accessed" diagnostics
# AND tells `from cpv_integrity import *` what to forward.
__all__ = [
    "CACHE_DIR",
    "CACHE_TTL",
    "HTTP_TIMEOUT_SEC",
    "MANIFEST_FILE",
    "REPO_NAME",
    "REPO_OWNER",
    "REPO_RAW_MAIN_URL",
    "REPO_RAW_TAG_URL",
    "USER_AGENT",
    "fetch_canonical_manifest",
    "main",
    "verify_self_integrity",
]


if __name__ == "__main__":
    # lane-534 / TRDD-HD4ANIV5: this entry point does not import cpv_validation_common before it starts programs,
    # so CPV own PATH is narrowed first (no empty/relative entries, no Claude Code plugin folders); every child
    # inherits the narrowed PATH.
    from cpv_validation_common import harden_process_path

    harden_process_path()

    sys.exit(main())
