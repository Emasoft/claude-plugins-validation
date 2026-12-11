---
name: cpv-pre-install-scan
description: Scan any skill / plugin / marketplace for security threats BEFORE installing it. Runs the MANDATORY native skillaudit scanner (50 rules / 486 patterns) + the full CPV security pipeline in a sandboxed tmp dir — never writes to ~/.claude/plugins/cache/. Use it before `claude plugin install`, before adding a remote skill, or any time you're about to run untrusted code.
argument-hint: <target> — local path, GitHub URL, owner/repo slug, or archive
---

# /cpv-pre-install-scan

Pre-install security gate. Scans an untrusted skill, plugin, or
marketplace **before** it lands in `~/.claude/plugins/cache/`.

## What it scans

The scanner runs all of:

* The full CPV security pipeline (27 in-process checks + 5 external
  scanners when available)
* The **MANDATORY** native skillaudit rule catalog (50 rules / 486
  patterns across 21 threat categories — credential theft, data
  exfiltration, prompt injection, MCP schema poisoning, A2A attacks,
  obfuscation, supply-chain, container escape, persistence, crypto
  theft, etc.)
* Invisible-Unicode / bidi-override detection
* Base64 + hex + Unicode-escape + char-code obfuscation decoders
* Hardcoded-secret detection (GitHub/AWS/Slack/Discord/Telegram/Vercel/npm/PyPI/OpenAI/Anthropic/Google/Stripe tokens, PEM keys, JWTs)

## How it works

```
cpv-pre-install-scan <target>
```

The target is fetched into `${TMPDIR}/cpv-preinstall-<uuid>/` — a
sandboxed work directory. The scanner runs read-only static
analysis. **No target code is executed.** When the scan completes
the sandbox is deleted.

Accepted target forms:

| Form | Example |
|------|---------|
| Local path | `cpv-pre-install-scan /path/to/plugin` |
| GitHub URL | `cpv-pre-install-scan https://github.com/owner/repo` |
| owner/repo slug | `cpv-pre-install-scan owner/repo` |
| Release URL | `cpv-pre-install-scan https://github.com/owner/repo/releases/tag/v1.2.3` |
| Single file URL | `cpv-pre-install-scan https://example.com/SKILL.md` |
| Local archive | `cpv-pre-install-scan plugin.tar.gz` |

## Exit codes

* `0` — completed scan with no blocking findings (zero CRITICAL, zero
  MAJOR). Review static mod capabilities before deciding to install.
* `1` — findings. CRITICAL or MAJOR present. **Do NOT install.**
* `2` — not scanned: usage error, fetch failure, or refused target. **Do NOT install.** A symlink that leaves the plugin, uses an absolute target, or loops back into a parent folder is refused this way, and so is a local checkout whose build artifacts link outside it (a `.venv` interpreter link, a linked `node_modules`): scan a clean clone or the git URL instead. For a fetch failure or a refused target with `--json`, stdout carries one error object with the keys `target`, `kind` (null), `result` (null), `verdict` (`"ERROR"`), `error` (the message, with control and invisible format characters escaped, at most 2000 characters) and `advice` (`"DO NOT INSTALL"`); an argparse usage error prints usage on stderr only.

## Iron rule

The skillaudit native scanner runs on EVERY pre-install scan. There
is no `CPV_NO_SKILLAUDIT`, no `--skip-skillaudit`, no opt-out. A
missing rule catalog is reported as CRITICAL.

When uncertain matches are detected (e.g. shell-keyword substring in
documentation), the scanner DEMOTES them to NIT-level "⚠ (demoted,
needs review)" findings instead of silently suppressing them — the
downstream security agents triage these for verification.

## Execution

```bash
uvx --python '>=3.12' --with pyyaml --with pathspec python "$CLAUDE_PLUGIN_ROOT/scripts/cpv_pre_install_scan.py" "$ARGUMENTS"
```

On exit:

* On exit 0, report no blocking findings, relay the "Mod capabilities:"
  block the script prints (each capability line, or its "No mod
  capabilities reported." line), and tell the user to review those static
  mod capabilities before deciding whether to install.
* Blocked → list the top 5 most severe findings inline, relay the
  "Mod capabilities:" block the script prints (each capability line, or its
  "No mod capabilities reported." line), and tell the user **NOT** to
  install; the report file path is printed for the
  user to share with the plugin author or the security agent.

The sandbox is cleaned up automatically (use `--keep-sandbox` to
preserve it for debugging).
