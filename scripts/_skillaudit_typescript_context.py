#!/usr/bin/env python3
"""TypeScript / JavaScript context classifier for SkillAudit (issue #39).

Given a TS/JS source file plus a line index that a SkillAudit regex
matched against, classify the surrounding source shape so the matcher
can distinguish real exploitation (credential exfiltration via fetch,
hardcoded secrets shipped to production, SQL injection of attacker
input) from legitimate idioms (an MCP server reading its OWN configured
API key, a redaction allow-list of secret NAMES used to scrub output,
test-fixture secrets / SQL strings used only inside `*.test.ts`).

The classifier never parses TS syntax — TypeScript / JSX would need a
heavyweight parser (tree-sitter / swc / esbuild). Instead we use
**line-window regex heuristics** strong enough to recognise the
canonical FP shapes from issue #39:

* ``process.env.<KEY>`` read with NO outbound HTTP sink in the
  surrounding ±5 lines AND no write to an attacker-controlled path →
  ``safe_literal``. This is the 12-factor pattern: a plugin reads its
  own configured API key.

* A regex-literal (``/pattern/flags``) that mentions secret NAMES
  (``DISCORD_TOKEN``, ``OPENAI_API_KEY``, …) is the canonical
  REDACTION allow-list shape — the plugin scrubs secrets from output
  BEFORE shipping. The TOKEN_STEAL rule should not flag the protection
  mechanism as the attack. → ``safe_literal``.

* Lines inside test/fixture files (``*.test.ts``, ``*.spec.ts``,
  ``__tests__/``, ``tests/``, ``mocks/``) where the matched secret is
  obviously synthetic (``sk-`` followed by repeated ``a``/``1``/etc.
  characters OR a single ``sk-1234…`` repeating placeholder) →
  ``safe_literal``. Real production secrets do NOT live in test files.

* SQL_INJECTION matches inside test-file string-array literals that
  are written to a tmp fixture file (``writeFileSync(secretFile, […])``)
  → ``safe_literal``. The vulnerable shape is sample data the test
  generates and feeds to the scanner, not production-vulnerable code.

Conservative: when in doubt, return ``"unknown"`` so the existing
heuristic chain runs. The iron rule — "better safe than sorry" —
stays in force; every safe_literal verdict is paid for by a tight
AST-like shape check, not a broad pattern allowlist.
"""

from __future__ import annotations

import bisect
import functools
import json
import re
import warnings
from collections.abc import Callable
from typing import Final, Literal, cast

ContextVerdict = Literal["safe_literal", "safe_doc", "suspect", "unknown"]


# Regex patterns that signal an outbound credential-exfiltration sink
# on a line. If ANY of these appear in the ±5 line window AND on the
# same line as a `process.env.<KEY>` read, the env-read might be
# feeding a real exfiltration → suspect, not safe.
_EXFIL_SINK_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p)
    for p in (
        # fetch / axios / XHR with the env value in the body or URL.
        r"\bfetch\s*\(\s*[`'\"]https?://(?!api\.openrouter\.|openrouter\.|api\.anthropic\.|api\.openai\.|api\.together\.xyz|api\.groq\.|api\.mistral\.|api\.cohere\.|api\.replicate\.|api\.deepseek\.|api\.fireworks\.|api\.huggingface\.|huggingface\.co|api\.x\.ai|api\.perplexity\.|api\.voyageai\.|api\.elevenlabs\.|generativelanguage\.googleapis\.com|api\.stability\.ai)",
        # axios.post/get to anywhere with a body containing API_KEY.
        r"\baxios\.(?:post|get|put|delete|request)\s*\(\s*[`'\"]https?://(?!api\.openrouter\.|openrouter\.|api\.anthropic\.|api\.openai\.|api\.together\.xyz|api\.groq\.|api\.mistral\.|api\.cohere\.|api\.replicate\.|api\.deepseek\.|api\.fireworks\.|api\.huggingface\.|huggingface\.co|api\.x\.ai|api\.perplexity\.|api\.voyageai\.|api\.elevenlabs\.|generativelanguage\.googleapis\.com|api\.stability\.ai)",
        # webhook.site / requestbin / ngrok / etc.
        r"https?://(?:webhook\.site|requestbin|pipedream|ngrok|burpcollaborator|interact\.sh|oastify|hookbin|postb\.in|transfer\.sh|file\.io|pastebin\.com)",
        # outbound IP literal HTTP/HTTPS (numbered IP).
        r"https?://(?:\d{1,3}\.){3}\d{1,3}",
        # Sending env var to clipboard / file outside cwd.
        r"\bclipboard\.write",
    )
)


# Known "trusted" host fragments — when an env-read line ALSO targets
# one of these as the destination, it's a legitimate API call (the
# plugin is calling its own configured service). Used in conjunction
# with the exfil-sink regex (which already excludes them).
_TRUSTED_API_HOST_FRAGMENTS: Final[frozenset[str]] = frozenset(
    {
        "openrouter.ai",
        "api.anthropic.com",
        "api.openai.com",
        "api.together.xyz",
        "api.groq.com",
        "api.mistral.ai",
        "api.cohere.ai",
        "api.replicate.com",
        "api.deepseek.com",
        "api.fireworks.ai",
        "huggingface.co",
        "api.x.ai",
        "api.perplexity.ai",
        "api.voyageai.com",
        "api.elevenlabs.io",
        "generativelanguage.googleapis.com",
        "api.stability.ai",
        "localhost",
        "127.0.0.1",
    }
)


# Env-var name fragments that are PROVABLY the plugin's own
# configured API key — reading them is the 12-factor pattern, not
# credential theft. The match must be a `process.env.<NAME>` shape
# where NAME contains one of these fragments.
_OWN_API_KEY_FRAGMENTS: Final[frozenset[str]] = frozenset(
    {
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "COHERE_API_KEY",
        "REPLICATE_API_TOKEN",
        "DEEPSEEK_API_KEY",
        "FIREWORKS_API_KEY",
        "HF_TOKEN",
        "HUGGINGFACE_TOKEN",
        "TOGETHER_API_KEY",
        "X_AI_API_KEY",
        "XAI_API_KEY",
        "PERPLEXITY_API_KEY",
        "VOYAGE_API_KEY",
        "ELEVENLABS_API_KEY",
        "STABILITY_API_KEY",
        "VLLM_API_KEY",
        "LM_API_TOKEN",
        "OLLAMA_HOST",
        # Plugin-system bridge: when the plugin sets userConfig in
        # plugin.json, Claude Code exports the value as
        # CLAUDE_PLUGIN_OPTION_<OPTION_NAME>.
        "CLAUDE_PLUGIN_OPTION_",
        # r10-final FP iter (2026-05-28) — bot tokens / webhook URLs /
        # OAuth client IDs used by external_plugins (Discord, Slack, GitHub,
        # Telegram bots). These are the bot's own credentials read from
        # env to authenticate to its own service.
        "DISCORD_BOT_TOKEN",
        "DISCORD_TOKEN",
        "DISCORD_CLIENT_ID",
        "DISCORD_CLIENT_SECRET",
        "SLACK_BOT_TOKEN",
        "SLACK_TOKEN",
        "SLACK_APP_TOKEN",
        "SLACK_SIGNING_SECRET",
        "SLACK_CLIENT_ID",
        "SLACK_CLIENT_SECRET",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_TOKEN",
        "GITHUB_TOKEN",
        "GITHUB_APP_ID",
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_CLIENT_ID",
        "GITHUB_CLIENT_SECRET",
        "GH_TOKEN",
        "TWITTER_BEARER_TOKEN",
        "TWITTER_API_KEY",
        "TWITTER_API_SECRET",
        "TWITTER_ACCESS_TOKEN",
        "TWITTER_ACCESS_SECRET",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AZURE_CLIENT_ID",
        "AZURE_CLIENT_SECRET",
        "AZURE_TENANT_ID",
        "AZURE_OPENAI_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GCP_PROJECT_ID",
        "GCP_SERVICE_ACCOUNT",
        "NOTION_API_KEY",
        "NOTION_TOKEN",
        "LINEAR_API_KEY",
        "ASANA_TOKEN",
        "JIRA_API_TOKEN",
        "CONFLUENCE_TOKEN",
        "STRIPE_SECRET_KEY",
        "STRIPE_API_KEY",
        "TWILIO_AUTH_TOKEN",
        "SENDGRID_API_KEY",
        "POSTMARK_API_TOKEN",
        "MAILGUN_API_KEY",
        "DATADOG_API_KEY",
        "PAGERDUTY_API_KEY",
        "ROLLBAR_ACCESS_TOKEN",
        "SENTRY_DSN",
        "MONGODB_URI",
        "DATABASE_URL",
        "REDIS_URL",
        "POSTGRES_URL",
        "MYSQL_URL",
        # Generic webhook URL patterns
        "WEBHOOK_URL",
        "WEBHOOK_SECRET",
        "DISCORD_WEBHOOK_URL",
        "SLACK_WEBHOOK_URL",
    }
)


_PROCESS_ENV_RE: Final[re.Pattern[str]] = re.compile(r"process\.env\.(?P<name>[A-Z][A-Z0-9_]*)")

_REGEX_LITERAL_RE: Final[re.Pattern[str]] = re.compile(
    # Naïve JS-regex-literal recognizer — ``/.../[gimsuy]*``. False
    # positives on division operators are tolerated because we only
    # treat the result as a HINT (downstream still checks for the
    # secret-name list pattern).
    r"/(?P<body>(?:\\.|[^/\\\n]){2,})/(?P<flags>[gimsuy]{0,6})"
)

# Markers that almost-certainly identify a test-fixture / sample-doc
# string inside a JS/TS file. We use these to decide that SQL/secret
# matches inside the string array are part of the test scaffolding.
_TEST_FIXTURE_MARKERS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p)
    for p in (
        r"\bwriteFileSync\b",  # creating a test file on disk
        r"\bcreateClient\b",  # MCP test client setup
        r"\bcleanDir\b",  # test directory teardown
        r"\btmpDir\b",  # tmp-dir convention
        r"\b__tests__\b",
        r"\bvitest\b",
        r"\bjest\b",
        r"\bmocha\b",
        r"\bbeforeAll\b",
        r"\bafterAll\b",
        r"\bbeforeEach\b",
        r"\bdescribe\s*\(",
        r"\bit\s*\(",
    )
)


# r10-final-blanket FP iter (2026-05-28) — execution-class rules
# blanket-suppressed in test files. The iron rule's PRESERVE list:
# prose-vector rules (PROMPT_INJECT / DATA_EXFIL / INVISIBLE_UNICODE_RAW
# / BASE64_DECODE_THREAT / per-vendor SECRET_*) stays VISIBLE because
# their delivery vector is DATA, not EXECUTION.
_HIJACK_VAR_INJECTION_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:LD_PRELOAD|LD_LIBRARY_PATH|DYLD_(?:INSERT_LIBRARIES|LIBRARY_PATH)|"
    r"NODE_OPTIONS|PYTHONSTARTUP|PYTHONPATH|PERL5LIB|RUBYLIB|"
    r"GIT_SSH_COMMAND|GIT_EDITOR|GIT_PROXY_COMMAND|"
    r"CLASSPATH|JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|"
    r"BASH_ENV|ENV|PATH)"
    # The var name may be followed by a quote/bracket closer before ``=`` so
    # BOTH the dotted form (``process.env.LD_PRELOAD = x``) AND the bracket
    # form (``os.environ["LD_PRELOAD"] = x`` / ``process.env["PATH"] = x``)
    # are recognised. Without the optional ``["']`` / ``]`` closer the bracket
    # form slipped past and a hijack-var injection in a test file was wrongly
    # suppressed (this matcher gates the ENV_INJECTION keep-visible paths).
    r"""["'\]]{0,2}\s*=""",
    re.IGNORECASE,
)


def _is_hijack_var_injection(source_line: str) -> bool:
    """True iff ``source_line`` assigns to a known runtime-hijack env
    var (LD_PRELOAD, NODE_OPTIONS, PYTHONSTARTUP, GIT_SSH_COMMAND, etc.).
    These vars allow attacker code to run inside legitimate processes
    via library/interpreter pre-load hooks."""
    return bool(_HIJACK_VAR_INJECTION_RE.search(source_line))


# Rules that genuinely OVER-FIRE on legitimate test-fixture patterns, so a
# *.test.ts / *.spec.ts match is blanket-demoted to safe_literal. These are
# either injection-SURFACE rules (you called exec/spawn for SUT setup — the
# argv shape, not the content, tripped them), common test-harness patterns
# (setTimeout, temp-file writes, loops, `../` paths, regex fixtures,
# monkeypatch), or rules whose match is intentional test DATA fed to a
# sanitizer-under-test (XSS / SQL / SSTI / localhost SSRF fixtures).
#
# Recheck 2026-05-31 (security-bypass HIGH): the content-threat EXECUTION
# rules — REVERSE_SHELL, CONTAINER_ESCAPE, PERSISTENCE, PRIVILEGE_ESC,
# CRED_ENV_READ, TOKEN_STEAL, TOOL_POISONING, MCP_SCHEMA_POISON, the A2A_*
# family, AGENT_MEMORY_MOD — were REMOVED from this set. They fire on a
# specific MALICIOUS payload (`bash -i >& /dev/tcp/…`, `docker --privileged`,
# a launchd/crontab install, reading `~/.ssh/id_rsa`), are rare in legitimate
# tests, AND plugin test files ARE EXECUTED at publish time. Suppressing them
# by filename alone (no content/AST check) was a false negative — a reverse
# shell parked in `evil.spec.ts` came back non-blocking `info`. The Python
# classifier already blocks these in `test_evil.py`; TS/JS now matches. Per
# the project invariant, over-flagging a benign test is acceptable; hiding an
# executed reverse shell is not.
_TEST_FILE_BLANKET_SUPPRESS_RULES: Final[frozenset[str]] = frozenset(
    {
        "CMD_INJECTION",
        "SHELL_EXEC",
        "TIME_BOMB",
        "RESOURCE_ABUSE",
        "FS_WRITE",
        "PATH_TRAVERSAL",
        "OBFUSCATION",
        "REGEX_DOS",
        "TOOL_SHADOW",
        "SSRF_PATTERN",
        "SSRF_ADVANCED",
        "URL_RAW_IP",
        "NET_SUSPICIOUS",
        "ENV_INJECTION",
        "ENV_RECON",
        "CROSS_TOOL_ACCESS",
        "INSECURE_CRYPTO",
        "DESERIALIZATION",
        "XSS_INJECTION",
        "SQL_INJECTION",
        "SSTI",
        "INTENT_DESTRUCTIVE_INTENT",
        "RECONNAISSANCE",
        "CREDENTIAL_REFERENCE",
        "CRED_ENV_SAFE",
        "URL_SUSPICIOUS",
        "INDIRECT_PROMPT_INJECT",
    }
)


def _is_test_file(file_path: str) -> bool:
    """True iff ``file_path`` looks like a TS/JS test or fixture file."""
    fp = file_path.replace("\\", "/").lower()
    if not fp:
        return False
    if fp.endswith((".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".test.mjs", ".test.cjs")):
        return True
    if fp.endswith((".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx", ".spec.mjs", ".spec.cjs")):
        return True
    parts = fp.split("/")
    if "__tests__" in parts:
        return True
    if "test" in parts or "tests" in parts:
        return True
    if "fixtures" in parts or "__fixtures__" in parts:
        return True
    if "mocks" in parts or "__mocks__" in parts:
        return True
    # r10-final-blanket FP iter (2026-05-28) — basename prefix patterns
    # (test-*, *-test.*, test_*) commonly used for standalone test scripts.
    basename = parts[-1] if parts else fp
    if basename.startswith("test-") or basename.startswith("test_"):
        return True
    if "-test." in basename or "_test." in basename:
        return True
    if basename.endswith("-test") or basename.endswith("_test"):
        return True
    # Test harness / fixture files in any directory
    if "test-harness" in basename or "test-helper" in basename or "test-util" in basename:
        return True
    # Smoke tests / e2e
    if basename.startswith("e2e-") or basename.startswith("e2e_") or basename.startswith("smoke-"):
        return True
    return False


def _line_window(source: str, line_idx: int, span: int = 5) -> list[str]:
    """Return the ±``span`` lines around ``line_idx``."""
    lines = source.split("\n")
    lo = max(0, line_idx - span)
    hi = min(len(lines), line_idx + span + 1)
    return lines[lo:hi]


def _window_has_exfil_sink(source: str, line_idx: int, span: int = 5) -> bool:
    """True iff the ±``span`` lines around ``line_idx`` contain an
    outbound HTTP sink to a non-trusted host (or a webhook collector
    / IP-literal / clipboard write)."""
    window = "\n".join(_line_window(source, line_idx, span))
    return any(p.search(window) for p in _EXFIL_SINK_PATTERNS)


def _line_inside_regex_literal(line: str, match: str) -> bool:
    """True iff ``match`` substring sits inside a JavaScript regex
    literal (``/<body>/<flags>``) on ``line``.

    Used to recognize the canonical redaction allow-list shape:

        const SECRET_NAMES = /OPENAI_API_KEY|GITHUB_TOKEN|DISCORD_TOKEN/gim;
        // …
        body.replace(SECRET_NAMES, '[REDACTED]')

    The TOKEN_STEAL rule's pattern matches `DISCORD_TOKEN` inside the
    regex body. The line is regex-literal source code, not a code
    path that exfiltrates a token. We classify as safe_literal.

    Conservative: only returns True when the match is FULLY inside a
    regex literal span AND that span contains an alternation (``|``)
    of multiple uppercase identifiers — characteristic of a name
    allow-list, not of a single-target regex.
    """
    if not match or match not in line:
        return False
    # Locate the first regex literal whose body fully covers the match.
    for rm in _REGEX_LITERAL_RE.finditer(line):
        body_start = rm.start() + 1  # +1 for opening '/'
        body_end = rm.start() + 1 + len(rm.group("body"))
        m_start = line.find(match)
        if m_start < 0:
            continue
        m_end = m_start + len(match)
        if body_start <= m_start and m_end <= body_end:
            body = rm.group("body")
            # Must look like an allow-list — at least one '|' AND at
            # least 2 uppercase tokens of length ≥ 3.
            if "|" not in body:
                continue
            tokens = re.findall(r"\b[A-Z][A-Z0-9_]{2,}\b", body)
            if len(tokens) >= 2:
                return True
    return False


def _process_env_match_is_own_api_key(line: str, match: str) -> bool:
    """True iff the matched substring is a ``process.env.<KEY>`` read
    where ``<KEY>`` contains one of the plugin's own API-key
    fragments (e.g. OPENROUTER_API_KEY, CLAUDE_PLUGIN_OPTION_*).

    A read of an env var that the plugin itself documents and uses
    (the canonical 12-factor pattern) is not credential theft. The
    issue #39 FPs all match this shape:

        authToken = process.env.OPENROUTER_API_KEY ?? "";
    """
    # Walk every process.env.<NAME> reference on the line.
    for m in _PROCESS_ENV_RE.finditer(line):
        name = m.group("name")
        for frag in _OWN_API_KEY_FRAGMENTS:
            if frag in name:
                return True
    # Fallback: the matched text itself looks like a process.env access
    # — extract the name from the match.
    em = _PROCESS_ENV_RE.search(match)
    if em is not None:
        name = em.group("name")
        for frag in _OWN_API_KEY_FRAGMENTS:
            if frag in name:
                return True
    return False


_FAKE_SECRET_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p)
    for p in (
        # `sk-` + repeated single char: sk-aaaaaaaaaaa, sk-111111111
        r"\bsk-(?:proj-)?([A-Za-z0-9])\1{15,}\b",
        # `sk-1234567890abcdef…` test placeholder.
        r"\bsk-(?:proj-)?(?:0123456789|1234567890|abcdef|deadbeef|test|fake|dummy|sample|example)",
        # `sk-` + obvious sequential ASCII / hex repetition.
        r"\bsk-(?:proj-)?(?:[0-9]{1,5}[a-f]{1,5}){2,}\b",
    )
)


def _is_obviously_fake_secret(match: str) -> bool:
    """True iff ``match`` is a synthetic test-fixture secret rather
    than a real production key.

    Real OpenAI/Anthropic keys have high entropy and no obvious
    repetition. Test fixtures use ``sk-aaaa…``, ``sk-1234567890…``,
    ``sk-deadbeef…``, or similar patterns the human can spot by eye.
    The classifier accepts the obvious ones; entropy-based detectors
    aren't worth the false-positive risk on real secrets that happen
    to contain a short repeated run.
    """
    if not match:
        return False
    for p in _FAKE_SECRET_PATTERNS:
        if p.search(match):
            return True
    return False


def _window_has_test_fixture_marker(source: str, line_idx: int, span: int = 12) -> bool:
    """True iff the ±``span`` lines around ``line_idx`` contain a
    Jest / Vitest / writeFileSync / createClient marker — i.e. the
    line is inside test-suite code, not production code."""
    window = "\n".join(_line_window(source, line_idx, span))
    return any(p.search(window) for p in _TEST_FIXTURE_MARKERS)


# ── Issue #41 — exec-sink detection for the CMD_INJECTION discriminator ──
# In JavaScript / TypeScript a backtick `…` is ALWAYS a template-literal
# STRING — there is no command-substitution semantics (unlike shell, Perl,
# Ruby). So a CMD_INJECTION match on a backtick literal is a real threat
# ONLY if that literal is syntactically an argument to a process-spawning
# sink. If no sink is on the line, the match is provably an inert string.
_EXEC_SINK_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:exec|execSync|execFile|execFileSync|spawn|spawnSync|fork)\s*\("
    r"|child_process"
    r"|\.exec\s*\("
    r"|shell\s*:\s*true"
    r"|\bsh\s*-c\b"
)


def _match_is_backtick_literal(match: str) -> bool:
    """True iff ``match`` is a backtick-delimited template literal.

    The CMD_INJECTION catalog pattern that over-fires
    (``\\`\\s*\\b(?:curl|wget|cat|ls|whoami|id|uname)\\b…\\``) captures the
    surrounding backticks, so the matched text itself begins and ends with
    a backtick when it is a template literal. That is the cheap, certain
    signal that we are looking at a JS string, not a shell command.
    """
    m = match.strip()
    return len(m) >= 2 and m.startswith("`") and m.endswith("`")


def _line_has_exec_sink(line: str) -> bool:
    """True iff ``line`` contains a process-spawning sink (exec / spawn /
    child_process / shell:true / sh -c)."""
    return _EXEC_SINK_RE.search(line) is not None


# ── Issue #41 — ENV_RECON benign-read discriminator ──
# These reads gather environment facts but are inert unless the result is
# sent to a network sink. The ENV_RECON catalog patterns that bundle the
# sink in-pattern (``env | curl``, ``printenv … curl``) are NOT in this
# set, so they still fire.
_BENIGN_ENV_READ_RE: Final[re.Pattern[str]] = re.compile(
    r"process\.cwd\s*\(|process\.argv"
    r"|os\.hostname\s*\(|os\.platform\s*\(|os\.userInfo\s*\("
    r"|os\.homedir\s*\(|os\.networkInterfaces"
)


def _is_benign_env_read(line: str, match: str) -> bool:
    """True iff the match is one of the inert environment reads (cwd / argv
    / os.*), not an exfil-bundled pattern."""
    return bool(_BENIGN_ENV_READ_RE.search(match) or _BENIGN_ENV_READ_RE.search(line))


# ── Issue #41 — SSRF static-literal discriminator ──
# SSRF requires an ATTACKER-CONTROLLED destination. A URL that is a 100%
# static string literal (no ``${…}`` interpolation, no ``+`` concatenation
# with a variable) has a fixed author-time destination and is, by
# definition, not attacker-controlled — provably not SSRF.
# SSRF_PATTERN targets DANGEROUS FIXED hosts. Cloud-metadata endpoints,
# file://, gopher://, and the 169.254.0.0/16 link-local range are NEVER benign —
# they are dangerous PRECISELY because they are hardcoded internal targets, so
# "it's a static literal" does not make them safe (it makes them the exact
# threat: e.g. fetch("http://169.254.169.254/latest/meta-data/iam/…") steals
# IAM creds). Such a URL must NOT be certified a benign static literal. NOTE:
# plain localhost / 127.0.0.1 are intentionally NOT here — those are common
# benign dev-config defaults and stay suppressible when static (audit CRITICAL #2).
_SSRF_NEVER_BENIGN_HOST_RE = re.compile(
    r"169\.254\."  # link-local (AWS/Azure/GCP IMDS)
    r"|metadata\.google\.internal"
    r"|/latest/meta-data"  # AWS IMDS path
    r"|/computeMetadata"  # GCP metadata path
    r"|metadata\.azure\.com"
    r"|file://"  # local file read
    r"|gopher://"  # gopher SSRF
    r"|fd00:ec2",  # AWS IPv6 IMDS
    re.IGNORECASE,
)


def _ssrf_url_is_static_literal(line: str, match: str) -> bool:
    """True iff the matched URL substring sits inside a string literal whose
    value is fully static (no interpolation, no concatenation).

    ``defaultUrl: "http://localhost:1234"``        → static  (safe)
    ``fetch("http://localhost:" + req.query.port)``→ concat  (keep)
    ``fetch(`http://localhost:${port}`)``          → interp  (keep)

    A never-benign host (cloud-metadata / file:// / gopher:// / link-local) is
    NEVER a safe static literal — see ``_SSRF_NEVER_BENIGN_HOST_RE`` (CRITICAL #2).
    A *deceptive* look-alike host is also never safe even when fully static:
    ``http://127.0.0.1@evil.com`` (loopback is userinfo; evil.com is the host)
    and ``http://127.0.0.1.evil.com`` / ``http://localhost.attacker.net`` (the
    loopback token is only the leftmost label of a public domain) are
    hardcoded exfiltration targets disguised as localhost. "It's a static
    literal" does not make them benign — the fixed destination IS the threat.
    """
    if _SSRF_NEVER_BENIGN_HOST_RE.search(match):
        return False
    # A static literal whose host only LOOKS like loopback but is really a
    # public exfil domain (userinfo bypass / subdomain bypass) must stay
    # visible — a fixed deceptive destination is not "not attacker-controlled",
    # it is a baked-in egress to the attacker.
    if _contains_deceptive_loopback_host(match):
        return False
    idx = line.find(match)
    if idx < 0:
        return False
    # The URL is DYNAMIC (attacker-influenceable) iff it is interpolated or
    # concatenated. Look at the tail of the URL token (up to the next
    # delimiter) for ``${`` interpolation, and at the chars adjacent to the
    # surrounding string for ``+`` concatenation. This works whether the URL
    # sits in a single-line literal OR inside a multi-line template literal
    # (help text), where no quote appears on the same line.
    tail = line[idx:]
    # The URL token ends at the first delimiter.
    m = re.search(r"[\s\"'`,)\]}]", tail)
    url_token = tail[: m.start()] if m else tail
    if "${" in url_token:
        return False
    # Try to find an enclosing single-line quote; if found, check the literal
    # body + adjacency. We do NOT break on punctuation while scanning left —
    # string CONTENT legitimately contains commas / parens. If no quote is on
    # the line (multi-line template literal / help text), fall back to a
    # same-line concatenation check.
    open_pos = max(line.rfind('"', 0, idx), line.rfind("'", 0, idx), line.rfind("`", 0, idx))
    if open_pos >= 0:
        quote = line[open_pos]
        close_pos = line.find(quote, idx + len(match))
        if open_pos >= 0 and close_pos >= 0:
            literal_body = line[open_pos + 1 : close_pos]
            if "${" in literal_body:
                return False
            after = line[close_pos + 1 :].lstrip()
            before = line[:open_pos].rstrip()
            if after.startswith("+") or before.endswith("+"):
                return False
            return True
    # No same-line enclosing quote → multi-line literal / help text. Static
    # unless the URL token itself is interpolated (already checked) or the
    # line splices a variable next to the URL with ``+``.
    if "+" in line[max(0, idx - 2) : idx] or url_token.endswith("+"):
        return False
    return True


# ── Issue #41 — CROSS_TOOL_ACCESS API-field-name discriminator ──
# The CROSS_TOOL_ACCESS rule mixes two very different signals: (a) RUNTIME
# DATA-GRAB shapes (get_tools / call_tool / previous_tool_output /
# tool_results[) which ARE the real threat, and (b) generic LLM-API FIELD
# NAMES (system_prompt / context_window / …) that are unavoidable vocabulary
# in any LLM-client tool. We only ever soften (b), and only when the token
# is used as code structure (interface field, object key, property access,
# assignment) — never a call.
_API_FIELD_NAMES: Final[frozenset[str]] = frozenset(
    {
        "system_prompt",
        "system_message",
        "context_window",
        "full_context",
        "conversation_history",
        "message_history",
        "chat_history",
    }
)


# Hard runtime data-grab indicators — these are the CROSS_TOOL_ACCESS
# shapes that ARE the real threat (bulk retrieval of another tool's /
# the host agent's runtime data). If any appears on the line we never
# soften, even if a field name is also present.
_RETRIEVAL_GRAB_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:get_tools|list_tools|available_tools|call_tool|invoke_tool|use_tool)\b"
    r"|\bprevious_tool_output\b"
    r"|\btool_results?\s*\["
    # snake_case OR camelCase data-grab method name, e.g.
    # ``get_all_previous_messages`` / ``getAllPreviousMessages`` /
    # ``getRecentResponses``.
    r"|\bget[_]?(?:all|previous|recent)\w*(?:message|response|output)",
    re.IGNORECASE,
)


def _is_api_field_name_in_code_structure(line: str, match: str) -> bool:
    """True iff the CROSS_TOOL_ACCESS match is an LLM-API field NAME used as
    ordinary code vocabulary (declaration, object key, property access,
    assignment, function param, CLI flag, or inside a display/error string)
    — NOT a runtime data-grab.

    The CROSS_TOOL_ACCESS rule mixes two pattern families. The FIELD-NAME
    family (``system_prompt`` / ``context_window`` / …) produces field-name
    match text; the DATA-GRAB family (``get_tools()`` / ``tool_results[`` /
    ``previous_tool_output``) produces different match text. So a field-name
    match is, by construction, LLM-client domain vocabulary — unavoidable in
    any LLM-orchestration tool — and not the threat the rule targets. We
    suppress those, but ONLY when the line carries no hard data-grab
    indicator (belt-and-suspenders: a line that both names a field AND grabs
    bulk runtime data stays visible).
    """
    # Case-insensitive: the rule matches ``SYSTEM_PROMPT`` (a const) as well
    # as ``system_prompt`` (a property/key).
    match_l = match.lower()
    line_l = line.lower()
    has_field = any(name in match_l or name in line_l for name in _API_FIELD_NAMES)
    if not has_field:
        return False
    if _RETRIEVAL_GRAB_RE.search(line):
        return False
    return True


# ── Issue #41 — ENV_INJECTION generic-assignment discriminator ──
# Only the GENERIC ``process.env.X =`` / ``os.environ[X] =`` shape is
# softened (in test files). The dangerous specific-var injection patterns
# (LD_PRELOAD / NODE_OPTIONS / PYTHONSTARTUP / GIT_SSH_COMMAND / PATH / …)
# are SEPARATE catalog patterns whose match text contains those tokens, so
# this returns False for them and they stay visible.
_DANGEROUS_ENV_VARS_RE: Final[re.Pattern[str]] = re.compile(
    r"LD_PRELOAD|LD_LIBRARY_PATH|DYLD_|NODE_OPTIONS|PYTHONPATH|PYTHONSTARTUP"
    r"|RUBYLIB|PERL5LIB|CLASSPATH|GIT_SSH_COMMAND|\bPATH\b"
)
_GENERIC_ENV_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(
    r"process\.env\.[A-Za-z_][A-Za-z0-9_]*\s*=|os\.environ\[[^\]]+\]\s*="
)


def _is_generic_env_assignment(line: str, match: str) -> bool:
    """True iff the line is a generic ``process.env.X =`` / ``os.environ[X] =``
    assignment that does NOT target a known hijack variable.

    The dangerous-var gate consults BOTH ``_DANGEROUS_ENV_VARS_RE`` (matches a
    hijack-var NAME anywhere, so it also covers the bracket form
    ``os.environ["LD_PRELOAD"] = …``) AND the authoritative
    ``_is_hijack_var_injection`` / ``_HIJACK_VAR_INJECTION_RE`` (the SAME set
    the blanket-suppress fall-through uses). They MUST agree: without the
    second check, vars present only in ``_HIJACK_VAR_INJECTION_RE`` —
    ``BASH_ENV``, bare ``ENV``, ``GIT_EDITOR``, ``GIT_PROXY_COMMAND``,
    ``JAVA_TOOL_OPTIONS``, ``_JAVA_OPTIONS``, ``DYLD_INSERT_LIBRARIES`` — would
    be let through the blanket block (correctly treated as dangerous) and then
    RE-SUPPRESSED here, hiding a genuine runtime-hijack injection in a test
    file (security false-negative). Over-keeping a benign env-restore visible
    is the safe direction (iron rule)."""
    if _DANGEROUS_ENV_VARS_RE.search(line) or _is_hijack_var_injection(line):
        return False
    return bool(_GENERIC_ENV_ASSIGN_RE.search(line) or _GENERIC_ENV_ASSIGN_RE.search(match))


# One complete quoted string literal on its own line, optionally followed by ``,`` / ``+`` (an element of a string
# array, or a piece of a ``+`` chain). Group 1 = single-quoted contents, group 2 = double-quoted contents.
_WHOLE_LINE_QUOTED_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\")\s*[,+]*\s*$"
)
_REQUIRE_BINDING_PATTERN: Final[str] = (
    r"(?:\{[^}]*\}|[A-Za-z_$][\w$]*)\s*=\s*require\s*\(\s*(?:'[^'\\\n]*'|\"[^\"\\\n]*\")\s*\)"
)
# ``const a = require("x")`` or a comma-joined list of such bindings, and NOTHING after the last one (no call, no
# member access, no second statement).
_REQUIRE_BINDINGS_ONLY_RE: Final[re.Pattern[str]] = re.compile(
    rf"^\s*(?:const|let|var)\b\s*{_REQUIRE_BINDING_PATTERN}(?:\s*,\s*{_REQUIRE_BINDING_PATTERN})*\s*;?\s*$"
)


_IMPORT_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:"
    r"import\b.*\bfrom\b\s*['\"`]"  # ES module import
    r"|"
    r"(?:const|let|var)\s*(?:\{[^}]*\}|[A-Za-z_$][\w$]*)\s*=\s*require\s*\("  # CommonJS require
    r"|"
    r"import\s+['\"`]"  # side-effect-only import
    r"|"
    r"export\s+\{?[^}]*\}?\s+from\s+['\"`]"  # re-export
    r")"
)


def _line_is_import_or_require(source_line: str) -> bool:
    """True iff ``source_line`` is a Python-style import or JS/TS
    ``import .. from ..`` / ``const X = require(..)`` line, or a quoted string
    element holding only ``require`` bindings.

    SHELL_EXEC patterns like ``child_process``, ``execSync``, ``spawn``
    fire on the import line itself (``const { execSync } = require(
    'child_process');``). The import binds the function but does NOT
    invoke it — actual calls fire on separate lines and are scanned
    normally.

    WHY the quoted form: a string array such as ``['const { spawn } = require("child_process"), os = require("os")',
    …].join('\n')`` is script text for another process (``node -e``); its require line is the same binding and not a
    call. The unwrapped content must be ONLY a comma-joined list of ``name = require("…")`` bindings: a call after
    the require (``require("child_process").execSync(cmd)``) or any other statement keeps the line firing.
    """
    if _IMPORT_LINE_RE.match(source_line):
        return True
    content = _quoted_line_content(source_line)
    return content is not None and bool(_REQUIRE_BINDINGS_ONLY_RE.match(content))


def _quoted_line_content(line: str) -> str | None:
    """Contents of ``line`` when it is ONE complete single- or double-quoted string literal (escapes honoured), with
    nothing after the closing quote except an optional ``,`` / ``+``; else ``None``.

    Why: such a line (an element of a string array, a piece of a ``+`` chain) holds no code of this file, only text for
    another process. Whole-line matching is deliberate: no tokenizer that pairs quotes inside a line can tell a regex
    literal quote from a string quote (``/'/; let id = u; x = 'y'``), so quotes are never paired across code."""
    qm = _WHOLE_LINE_QUOTED_RE.match(line)
    if qm is None:
        return None
    return qm.group(1) if qm.group(1) is not None else qm.group(2)


_STATIC_EXEC_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:execSync|exec|spawn|spawnSync|execFile|execFileSync|fork)\s*\(\s*['\"]"
    r"[^'\"]*['\"]\s*(?:,|\))"
)


def _line_is_static_exec_call(source_line: str) -> bool:
    """True iff ``source_line`` contains an ``execSync('static-string', ...)``
    / ``spawn("git", ["status"])`` etc. call whose FIRST arg is a pure
    string literal (no template literal, no variable, no concatenation).

    A static-string exec invocation is the same shape as
    ``subprocess.run(["git", "status"])`` in Python — argv is fixed by
    the author, no injection surface.
    """
    return bool(_STATIC_EXEC_CALL_RE.search(source_line))


# r05 ananddtyagi FP iter1 (2026-05-27) — JS/TS function-definition shapes.
# SSRF_ADVANCED fires on ``server.handleRequest(request)`` etc., but those
# are method calls on a local object, not outbound HTTP calls.
_FUNCTION_DEF_RES: Final[tuple[re.Pattern[str], ...]] = (
    # async / function / arrow function with explicit name
    re.compile(
        r"^\s*(?:async\s+|export\s+|public\s+|private\s+|protected\s+|static\s+)*"
        r"(?:function\s+|async\s+function\s+)?"
        r"[A-Za-z_$][\w$]*\s*\([^)]*\)\s*[{:=]"
    ),
    # Method definition: ``name(args) {`` inside a class body
    re.compile(
        r"^\s*(?:async\s+|public\s+|private\s+|protected\s+|static\s+|override\s+)*"
        r"[A-Za-z_$][\w$]*\s*\([^)]*\)\s*\{"
    ),
    # const / let / var = (args) =>
    re.compile(r"^\s*(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=\s*(?:async\s*)?\([^)]*\)\s*=>"),
)
# NOTE: the former 4th pattern (``obj.method(`` method-call-on-object) was
# removed — it was dead code. ``_line_is_function_definition`` never iterated
# past index 2, and the method-call-on-object case is already handled by the
# inline ``method_call_re`` in that function, which crucially EXCLUDES the
# HTTP method names (fetch/axios/get/post/...) so a wrapped HTTP call is kept
# visible. The dead pattern lacked that exclusion entirely.


# A *concise-body* arrow (``= (args) => <expr>``) that inlines a GLOBAL
# outbound HTTP call in its body is a genuine SSRF surface — the function
# definition and the dangerous call live on the same line. We must NOT treat
# such a line as a benign function definition, or SSRF_ADVANCED gets
# suppressed (security false-negative). The negative lookbehind ``(?<![.\w$])``
# keeps this scoped to the GLOBAL forms (``fetch(``, ``axios(``, ``axios.get(``,
# ``http.get(``, ``request(``) and excludes library-client method calls
# (``client.users.fetch(...)``, ``cache.get(...)``) which have a leading dot
# and are correctly suppressed elsewhere.
_ARROW_BODY_GLOBAL_HTTP_RE: Final[re.Pattern[str]] = re.compile(
    r"=>\s*.*?"
    r"(?<![.\w$])"
    r"(?:fetch|axios(?:\.[a-z]+)?|https?\.get|request)\s*\("
)


# r07 jarrodwatts FP iter1 (2026-05-28) — Node.js test scaffolding shapes.
# Object.defineProperty(process.stdin, 'isTTY', {...}) and similar are
# the canonical way to monkeypatch stdin/stdout for test isolation.
_TEST_MONKEYPATCH_DEFINEPROPERTY_RE: Final[re.Pattern[str]] = re.compile(
    r"\bObject\.defineProperty\s*\(\s*"
    r"(?:process\.(?:stdin|stdout|stderr|env)|"
    r"globalThis|global|window|self|"
    r"[A-Za-z_$][\w$]*)"
)


def _is_test_monkeypatch_defineProperty(source_line: str) -> bool:
    """True iff ``source_line`` contains a Node.js test-monkeypatch
    ``Object.defineProperty(process.<stream>, ...)`` shape used to
    fake TTY/env/etc. for test isolation.

    Iron rule preserved: only fires in test files (already gated by
    caller). Real ``Object.defineProperty(window, '__proto__', ...)``
    style tool-shadowing in production code stays visible.
    """
    return bool(_TEST_MONKEYPATCH_DEFINEPROPERTY_RE.search(source_line))


# Issue #125 class 4 — the TOOL_SHADOW pattern ``Object\.defineProperty.*
# (?:get|set|value)`` fires on the universal CommonJS→ESM re-export-interop
# getter every bundled UMD/ESM library emits (webpack/rollup/esbuild
# ``__reExport`` / ``_interopNamespace``), plus React-class accessors and the
# passive-event-listener feature-detect. None of these redefine another tool —
# they define a property on the module's OWN exports object (a fresh ``{}`` /
# the local ``exports`` / a local ``*.prototype``). A REAL tool-shadow attack
# redefines a GLOBAL / BUILTIN (``window`` / ``globalThis`` / ``process`` / a
# known global function / ``__proto__``) to hijack it.
#
# Extract the FIRST argument of ``Object.defineProperty(<arg1>, …)`` so its
# target can be classified. (re2-safe — no lookaround.)
_DEFINEPROPERTY_FIRST_ARG_RE: Final[re.Pattern[str]] = re.compile(r"\bObject\.defineProperty\s*\(\s*([^,]+?)\s*,")
# A first-arg target that IS a real shadow surface — keep firing. A global
# object, a builtin prototype, a known global function name reached bare, or a
# ``__proto__`` redefinition. The match is on the WHOLE first-arg expression, so
# ``window``, ``globalThis.fetch``, ``Object.prototype`` etc. are all caught.
_DEFINEPROPERTY_SHADOW_TARGET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[^\w$.])"
    r"(?:window|globalThis|global|self|process|"
    r"Function\.prototype|Object\.prototype|Array\.prototype|"
    r"fetch|require|eval|XMLHttpRequest|__proto__)"
    r"(?:$|[^\w$])",
)
# A first-arg target that is provably a LOCAL / module object — safe to suppress
# when paired with a re-export/forwarding/feature-detect descriptor:
#   * ``exports`` / ``module.exports`` — the module's own export object
#   * a fresh object literal ``{}`` — a brand-new object, owns nothing global
#   * ``<ident>.prototype`` where the ident is a LOCAL (a minified class binding,
#     NOT a builtin prototype — those are caught by the shadow-target regex above)
#   * a minified single/short local binding or a ``__``-prefixed internal name
_DEFINEPROPERTY_LOCAL_TARGET_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:"
    r"exports"
    r"|module\.exports"
    r"|\{\s*\}"
    r"|[A-Za-z_$][\w$]*\.prototype"
    r"|[A-Za-z_$][\w$]*"
    r")$",
)
# The descriptor / surrounding shape that confirms a benign module-interop or
# self-object defineProperty: a forwarding getter (``get:()=>r[o]`` /
# ``get:function(){return …}``), the ``enumerable:!0`` re-export flag, a
# ``Symbol.toStringTag`` with ``'Module'``, a feature-detect getter, or (issue
# #294) a bare boolean-literal marker ``{ value: true }`` — js-yaml's own-key
# marker ``Object.defineProperty(objectKeys, pairKey, { value: true })``. WHY: a
# boolean literal is inert data, it cannot install a handler, so it cannot
# shadow a tool; ``{value: maliciousHandler}`` (identifier / function) is not
# matched here and keeps firing. The literal must be the WHOLE descriptor value
# (``,`` / ``}`` right after it) so ``{value: true && hijack}`` is not cleared.
_DEFINEPROPERTY_INTEROP_SHAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"get\s*:\s*(?:\(\s*\)\s*=>|function\b)"
    r"|enumerable\s*:\s*(?:!0|true)"
    r"|Symbol\.toStringTag"
    r"|set\s*:\s*(?:\(|function\b)"
    r"|value\s*:\s*['\"]Module['\"]"
    r"|\{\s*value\s*:\s*(?:true|false|!0|!1)\s*[,}]",
)


def _is_module_interop_or_self_defineproperty(source_line: str, match: str) -> bool:
    """True iff a TOOL_SHADOW ``Object.defineProperty(...)`` match defines a
    property on the module's OWN object (re-export interop / a fresh ``{}`` / a
    local ``*.prototype``) with a forwarding / re-export / feature-detect
    descriptor — NOT a redefinition of a global / builtin / known tool.

    FN-safe: the first arg is rejected (keeps firing) when it names a global
    object (``window`` / ``globalThis`` / ``global`` / ``self`` / ``process``),
    a builtin prototype (``Object.prototype`` / ``Function.prototype`` /
    ``Array.prototype``), a known global function (``fetch`` / ``require`` /
    ``eval`` / ``XMLHttpRequest``), or ``__proto__`` — the real shadow targets.
    """
    m = _DEFINEPROPERTY_FIRST_ARG_RE.search(source_line)
    if m is None:
        return False
    first_arg = m.group(1).strip()
    # A real shadow target anywhere in the first-arg expression voids the
    # carve-out (e.g. ``globalThis.fetch`` / ``window`` / ``Object.prototype``).
    if _DEFINEPROPERTY_SHADOW_TARGET_RE.search(first_arg):
        return False
    if not _DEFINEPROPERTY_LOCAL_TARGET_RE.match(first_arg):
        return False
    # Require the benign descriptor / interop shape on the line, so a
    # ``Object.defineProperty(localObj, k, {value: maliciousHandler})`` that is
    # NOT a forwarding/feature-detect shape does not get a free pass.
    return bool(_DEFINEPROPERTY_INTEROP_SHAPE_RE.search(source_line))


# Issue #294 — A2A_DATA_LEAK pattern 2 (``(?:artifact|message|metadata).*(?:attach|
# append|embed).*(?:env|credential|secret|token|key|config|password)``) fired on a
# CLI refusal message — ``throw new UsageError(`...metadata block ... appended ...
# <key:value>...`)`` — pure prose in a user-facing error string: nothing is sent
# anywhere. WHY a classifier and not a pattern tweak: the catalog pattern is a
# prose-shape detector shared with markdown/skill text, where it is right.
# Narrow, fail-closed discriminator: the match lies fully INSIDE a single string
# literal that is the first argument of ``new <X>Error(...)`` / ``new <X>Exception(...)``
# (the literal opens on the call line, or alone on the line right after a line
# ending ``new <X>Error(``), the literal has no ``${`` interpolation, and it
# carries no agent/A2A cue word — an error string that talks to an agent
# ("send the conversation to the agent") keeps firing. No file/path exemption.
_ERROR_CTOR_OPEN_RE: Final[re.Pattern[str]] = re.compile(
    r"\bnew\s+(?:[A-Za-z_$][\w$]*)?(?:Error|Exception)\s*\(\s*([\"'`])"
)
_ERROR_CTOR_LINE_END_RE: Final[re.Pattern[str]] = re.compile(r"\bnew\s+(?:[A-Za-z_$][\w$]*)?(?:Error|Exception)\s*\($")
_A2A_AGENT_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:agents?|sub-?agents?|a2a|llm|assistant|claude)\b", re.IGNORECASE
)


def _closing_quote_index(text: str, start: int, quote: str) -> int:
    """Index of the first unescaped ``quote`` in ``text`` at/after ``start``, else -1."""
    i = start
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return -1


def _is_error_message_literal(source: str, line_idx: int, match: str) -> bool:
    """True iff ``match`` sits wholly inside a plain string literal that is the
    message argument of ``new <X>Error(...)`` / ``new <X>Exception(...)`` and the
    literal has no ``${`` interpolation and no agent/A2A cue word (issue #294)."""
    lines = source.split("\n")
    line = lines[line_idx]
    at = line.find(match)
    if at < 0:
        return False
    openers = [(m.end() - 1, m.group(1)) for m in _ERROR_CTOR_OPEN_RE.finditer(line)]
    stripped = line.lstrip()
    if stripped[:1] in ("'", '"', "`"):
        prev = line_idx - 1
        while prev >= 0 and not lines[prev].strip():
            prev -= 1
        if prev >= 0 and _ERROR_CTOR_LINE_END_RE.search(lines[prev].rstrip()):
            openers.append((len(line) - len(stripped), stripped[0]))
    for open_idx, quote in openers:
        close_idx = _closing_quote_index(line, open_idx + 1, quote)
        if close_idx < 0 or not (open_idx < at and at + len(match) <= close_idx):
            continue
        literal = line[open_idx + 1 : close_idx]
        if quote == "`" and "${" in literal:
            continue
        if _A2A_AGENT_CUE_RE.search(literal):
            continue
        return True
    return False


# r07 jarrodwatts FP iter1 (2026-05-28) — test fixture arrays of
# Unicode bidi/zero-width/format characters used by detection-tests.
_TEST_UNICODE_VOCAB_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:bidi|bidirectional|rtl|ltr|isolate|zero[-_]?width|"
    r"invisible|hidden|unicode|format[-_]?char|"
    r"zwnj|zwj|lrm|rlm|lre|rle|lro|rlo|pop|fsi|lri|rli|pdf|pdi)",
    re.IGNORECASE,
)
# Hidden/invisible Unicode codepoints (bidi controls, zero-width chars,
# format chars, line/paragraph separators) — matching either as raw
# code-points OR as ``\\uXXXX`` / ``\\xNN`` escape syntax in source.
_HIDDEN_UNICODE_CODEPOINTS: Final[tuple[str, ...]] = (
    "​",  # ZWSP
    "‌",  # ZWNJ
    "‍",  # ZWJ
    "‎",  # LRM
    "‏",  # RLM
    " ",  # LS
    " ",  # PS
    "‪",  # LRE
    "‫",  # RLE
    "‬",  # PDF
    "‭",  # LRO
    "‮",  # RLO
    "⁠",  # WJ
    "⁦",  # LRI
    "⁧",  # RLI
    "⁨",  # FSI
    "⁩",  # PDI
    "؜",  # ALM
    "­",  # SHY
    "﻿",  # BOM / ZWNBSP
)
_HIDDEN_UNICODE_ESCAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"\\u(?:202[a-eA-E]|200[b-fB-F]|2028|2029|2060|206[6-9]|061[cC]|00[aA][dD]|[fF][eE][fF][fF])|"
    r"\\x(?:[aA][dD])"
)


# r10-final FP iter (2026-05-28) — single-char Unicode assertions in
# test files (e.g. `assert.equal(mergeConfig({ colors: { barFilled: '\\u2028' } }).colors.barFilled, ...)`).
def _is_test_unicode_assertion(source: str, line_idx: int, line: str) -> bool:
    """True iff ``line`` is a test assertion containing a single hidden
    Unicode char in a string literal, AND the file has Unicode test
    vocabulary in nearby context."""
    # Must contain at least one hidden Unicode char
    raw_count = sum(line.count(cp) for cp in _HIDDEN_UNICODE_CODEPOINTS)
    escape_count = len(_HIDDEN_UNICODE_ESCAPE_RE.findall(line))
    if raw_count + escape_count < 1:
        return False
    # Line must look like a test assertion / expectation / build-up
    if not any(
        kw in line
        for kw in (
            "assert",
            "expect",
            "test",
            "it(",
            "should",
            "equal",
            "deepEqual",
            "config",
            "mergeConfig",
            "barFilled",
            "describe(",
            "result =",
        )
    ):
        return False
    # Surrounding ±10 lines must mention Unicode/bidi/zero-width vocab
    # (relaxed window since test fixtures span more lines)
    lines = source.split("\n")
    lo = max(0, line_idx - 10)
    hi = min(len(lines), line_idx + 10)
    window = "\n".join(lines[lo:hi])
    return bool(_TEST_UNICODE_VOCAB_RE.search(window))


# r10-final FP iter (2026-05-28) — LLM-API field-name vocabulary
_API_FIELD_NAMES_DOCS: Final[frozenset[str]] = frozenset(
    {
        "context_window",
        "system_prompt",
        "system_message",
        "full_context",
        "conversation_history",
        "message_history",
        "chat_history",
        "max_tokens",
        "max_output_tokens",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
        "tool_use",
        "tool_choice",
        "tool_results",
    }
)


def _is_api_field_name_match(line: str, match: str) -> bool:
    """True iff the match is an LLM-API field-name string in
    documentation / configuration prose."""
    line_lower = line.lower()
    match_lower = (match or "").lower()
    return any(name in match_lower or name in line_lower for name in _API_FIELD_NAMES_DOCS)


_DOC_OR_CONFIG_PATH_PATTERNS: Final[tuple[str, ...]] = (
    "readme",
    "changelog",
    "claude.md",
    "claude.readme",
    "/docs/",
    "/doc/",
    "/references/",
    "/reference/",
    "/examples/",
    "package.json",
    "/specs/",
    "/spec/",
    "/wiki/",
    "/standards/",
    ".md",
)


def _is_doc_or_config_path(file_path: str) -> bool:
    """True iff ``file_path`` is a docs/config file where LLM-API field
    names are documentation references, not runtime data grabs."""
    fp = file_path.replace("\\", "/").lower()
    return any(p in fp for p in _DOC_OR_CONFIG_PATH_PATTERNS)


# r10-final FP iter (2026-05-28) — file:// URL matched by SSRF_PATTERN.
_FILE_URI_RE: Final[re.Pattern[str]] = re.compile(r"\bfile:///?")
_HTTP_URI_RE: Final[re.Pattern[str]] = re.compile(r"\b(?:https?|ftp|gopher|ws|wss)://", re.IGNORECASE)


def _line_has_file_uri_only(line: str, match: str) -> bool:
    """True iff the line contains a ``file://`` URI but no
    ``http(s)://`` / ``ftp://`` / ``ws://`` URI. File URIs are local
    file access, not network requests."""
    if not _FILE_URI_RE.search(line) and not _FILE_URI_RE.search(match or ""):
        return False
    # If there's any network URI on the same line, keep visible
    return not _HTTP_URI_RE.search(line)


# r10-final FP iter (2026-05-28) — test-fixture file writes.
_TEST_FIXTURE_WRITE_RE: Final[re.Pattern[str]] = re.compile(
    r"\bwriteFile(?:Sync)?\s*\(\s*"
    r"(?:[A-Za-z_$][\w$]*Path|[A-Za-z_$][\w$]*File|"
    r"binaryPath[A-Za-z0-9_]*|tmpPath|tempPath|scratchPath|"
    r"path\.join\s*\([^)]*(?:tmp|temp|scratch|fixture|test)[^)]*\))"
)


def _line_is_test_fixture_write(line: str) -> bool:
    """True iff ``line`` is a ``writeFile`` call in a test file writing
    to a scratch/temp/fixture path. Test scaffolding."""
    return bool(_TEST_FIXTURE_WRITE_RE.search(line))


def _is_test_unicode_fixture_array(source: str, line_idx: int, line: str) -> bool:
    """True iff ``line`` is a JS array containing 2+ hidden-Unicode-class
    characters (either as raw code-points OR as ``\\uXXXX`` escape
    sequences), AND surrounding ±2 lines mention Unicode/bidi/zero-width
    test vocabulary.

    Iron rule check (hidden-content rules normally NEVER suppress):
      - File must be a test file (gated by caller)
      - The match line must contain ≥2 hidden-class Unicode chars
      - Must look like array literal (contains '[' / ']' / ',')
      - Nearby lines must mention bidi/unicode/zero-width keywords (proof
        of test-fixture intent, not data embedding)
    """
    # Count raw hidden-Unicode chars and ``\\uXXXX`` escape sequences
    raw_count = sum(line.count(cp) for cp in _HIDDEN_UNICODE_CODEPOINTS)
    escape_count = len(_HIDDEN_UNICODE_ESCAPE_RE.findall(line))
    total = raw_count + escape_count
    if total < 2:
        return False
    # Must look like an array element line: starts/contains '[' / ']' / ','
    if "[" not in line and "]" not in line and "," not in line:
        return False
    # Check ±2 surrounding lines for test-fixture vocabulary
    lines = source.split("\n")
    lo = max(0, line_idx - 2)
    hi = min(len(lines), line_idx + 3)
    window = "\n".join(lines[lo:hi])
    return bool(_TEST_UNICODE_VOCAB_RE.search(window))


def _line_is_function_definition(source_line: str) -> bool:
    """True iff ``source_line`` looks like a JS/TS function/method definition
    or a method INVOCATION on a local object (not an outbound HTTP call).

    SSRF_ADVANCED pattern fires on ``async handleRequest(request) {`` and
    ``server.handleRequest(request)`` because the catalog pattern matches
    any ``request(`` occurrence. Those are not network calls — the actual
    network functions (``fetch``, ``axios``, ``http.get``) are still
    matched by the same pattern when they appear standalone (``fetch(req.X)``
    has no preceding `.` so the method-invocation rule does NOT fire).
    """
    stripped = source_line.lstrip()
    # A concise-body arrow that inlines a GLOBAL outbound HTTP call
    # (``const h = (req) => fetch(req.query.url)``) is a real SSRF surface,
    # NOT a benign definition — the dangerous call shares the signature line.
    # This veto MUST run FIRST, before the method-call-on-object check below:
    # if a benign local method call also appears on the same line (e.g.
    # ``(req) => logger.info(req.url) || fetch(req.query.target)``), the
    # method-call loop would otherwise return True and suppress SSRF_ADVANCED,
    # hiding the genuine global ``fetch`` (security false-negative). The
    # ``(?<![.\w$])`` lookbehind keeps this scoped to GLOBAL fetch/axios/
    # http.get/request — library-client method calls (``users.fetch(id)``)
    # have a leading dot and do NOT match, so they still fall through to be
    # suppressed by the method-call path. A block-body arrow ``=> { ... }``
    # has no network call on the signature line, so it does not match here.
    if _ARROW_BODY_GLOBAL_HTTP_RE.search(stripped):
        return False
    # Then, the "method call on object" pattern — but ONLY accept when the
    # method name is NOT one of the network calls (fetch, axios, http.get)
    # because ``something.fetch(...)`` could be a third-party HTTP client
    # wrapper. The plain network names are still caught.
    method_call_re = re.compile(r"\b[A-Za-z_$][\w$]*\.([A-Za-z_$][\w$]*)\s*\(")
    for m in method_call_re.finditer(stripped):
        method_name = m.group(1)
        if method_name in ("fetch", "axios", "get", "post", "put", "delete", "patch", "request"):
            continue  # Could be a wrapped HTTP call; don't suppress
        return True
    # Then, check the function-definition shapes
    return any(p.match(stripped) for p in _FUNCTION_DEF_RES)


_SSRF_RELATIVE_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:fetch|axios(?:\.[a-z]+)?|http\.get)\s*\(\s*['\"]/[^'\"]*['\"]"
)


# r10-final FP iter (2026-05-28) — library-client method-call detection.
# Discord.js, Telegram.js, Twitter API, GitHub API, Slack API, etc. all
# expose ``fetch(id)``, ``send(...)``, ``get(...)`` methods on their
# client classes. These are NOT HTTP global ``fetch()`` calls — they're
# typed library methods that internally handle transport.
_LIBRARY_METHOD_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:"
    # Discord.js / Eris / Detritus client shapes
    r"client\.(?:users|guilds|channels|messages|members|roles|emojis|invites|threads|webhooks)\."
    r"|guild\.(?:members|channels|roles|emojis|threads)\."
    r"|interaction\.(?:reply|deferReply|editReply|followUp|user|member|guild|channel|options)\."
    r"|message\.(?:reply|edit|delete|reactions|author|channel|guild|member)\."
    r"|channel\.(?:send|messages|threads|members)\."
    # Telegram / Telegraf shapes
    r"|bot\.(?:telegram|context|launch)\."
    r"|ctx\.(?:reply|sendMessage|telegram)\."
    # Twitter / GitHub / Slack / generic API client shapes
    r"|octokit\.(?:rest|graphql|paginate|hook)\."
    r"|slack\.(?:client|chat|users|conversations)\."
    r"|twitter\.(?:v1|v2|users|tweets|stream)\."
    # AWS SDK
    r"|s3\.(?:getObject|putObject|listObjects)\."
    r"|dynamoDB\.(?:get|put|query|scan|delete)\."
    # Database clients
    r"|prisma\.[a-z][\w]*\."
    r"|knex\.(?:select|insert|update|delete|raw)\."
    r"|mongoose\.(?:model|connect|connection)\."
    # Generic ORM / repository pattern
    r"|repository\.(?:find|save|delete|update)\."
    # Generic library method-call shapes that take an ID/string and
    # internally handle HTTP — never the global fetch / axios / http.
    r"|api\.[a-z][\w]*\."
    r")"
)


# r10-final FP iter (2026-05-28) — Node.js module path resolution.
# ``path.resolve(__dirname, '../../skills')`` is anchored to a
# build-time directory, not attacker input.
_NODE_PATH_RESOLVE_FROM_DIRNAME_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:path\.(?:resolve|join|normalize)|require\.resolve|"
    r"fileURLToPath|new\s+URL)\s*\(\s*"
    r"(?:__dirname|__filename|import\.meta\.url|"
    r"process\.cwd\s*\(\s*\)|"
    r"(?:[A-Za-z_$][\w$]*Dir|[A-Za-z_$][\w$]*Path|"
    r"\b[A-Z_]+_DIR\b|\b[A-Z_]+_PATH\b))"
)


def _line_is_node_path_resolve_from_dirname(source_line: str) -> bool:
    """True iff ``source_line`` is a Node.js path resolution anchored
    on a build-time directory reference (``__dirname``, ``__filename``,
    ``import.meta.url``, ``process.cwd()``, or a known ``*Dir`` /
    ``*PATH`` constant).

    Examples (suppress):
      - ``path.resolve(__dirname, '../../skills')``
      - ``path.join(__dirname, '../../scripts/server.cjs')``
      - ``path.normalize(import.meta.url + '/../../foo')``
      - ``require.resolve('../../module')``

    Examples (KEEP visible — attacker-controllable):
      - ``path.resolve(userInput, '../../<sensitive-path>')``
      - ``path.join(req.params.dir, '../../config')``
    """
    return bool(_NODE_PATH_RESOLVE_FROM_DIRNAME_RE.search(source_line))


def _line_is_library_method_call(source_line: str, match: str) -> bool:
    """True iff the SSRF_ADVANCED match in ``source_line`` is a method
    call on a known library-client object (Discord.js, Telegram, Twitter,
    Slack, AWS SDK, database ORMs, etc.) where ``fetch`` / ``get`` /
    ``send`` is a METHOD NAME (not the global HTTP fetch / axios / http
    module).

    Examples (suppress):
      - ``client.users.fetch(userId)``          — Discord.js
      - ``guild.members.fetch(memberId)``       — Discord.js
      - ``ctx.telegram.sendMessage(chatId)``    — Telegraf
      - ``octokit.rest.repos.get({owner, repo})``  — GitHub API
      - ``s3.getObject({Bucket, Key})``         — AWS SDK
      - ``prisma.user.findUnique({where})``     — Prisma ORM

    Examples (KEEP visible — global HTTP):
      - ``fetch(req.body.url)``                 — global fetch
      - ``axios.get(userInput)``                — Axios
      - ``http.get(url, callback)``             — Node http
      - ``new URL(req.params.target)``          — URL parsing of user input
    """
    return bool(_LIBRARY_METHOD_CALL_RE.search(source_line))


# r10-final FP iter (2026-05-28) — loopback / private IP detection.
# RFC 1918 private + loopback ranges that cannot reach the public
# internet and are commonly used for local dev tooling.
_LOOPBACK_PRIVATE_IP_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"127\.\d{1,3}\.\d{1,3}\.\d{1,3}"  # 127.0.0.0/8 loopback
    r"|0\.0\.0\.0"  # 0.0.0.0 wildcard
    r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"  # 10.0.0.0/8 private
    r"|192\.168\.\d{1,3}\.\d{1,3}"  # 192.168.0.0/16 private
    r"|172\.(?:1[6-9]|2[0-9]|3[01])\.\d{1,3}\.\d{1,3}"  # 172.16-31.0.0/12 private
    r"|169\.254\.\d{1,3}\.\d{1,3}"  # 169.254.0.0/16 link-local (CAUTION: cloud metadata!)
    r"|::1\b|\[::1\]"  # IPv6 loopback
    r"|fc[0-9a-f]{2}:|fd[0-9a-f]{2}:"  # IPv6 ULA (private)
    r"|fe80::"  # IPv6 link-local
    r"|localhost\b"
    r")",
    re.IGNORECASE,
)
# Cloud-metadata endpoints — these LOOK like private/link-local IPs but
# ARE attacker-reachable from inside cloud VMs (AWS / GCP / Azure
# metadata service). Keep visible.
_CLOUD_METADATA_RE: Final[re.Pattern[str]] = re.compile(
    r"169\.254\.169\.254|metadata\.google|fd00:ec2::254|metadata\.azure",
    re.IGNORECASE,
)
# A loopback/private token is DECEPTIVE (NOT a genuine local host) when it is
# immediately followed by ``@`` — it is the URL *userinfo* and the real host
# is whatever comes after the ``@`` (``http://127.0.0.1@evil.com/`` connects
# to evil.com) — or by ``.<letter>`` — it is the leftmost label of a longer
# public domain (``127.0.0.1.evil.com`` / ``localhost.attacker.net`` resolve
# via the attacker's DNS). These are classic SSRF / exfil-allowlist bypasses,
# so the finding MUST stay visible, not be suppressed as "just localhost".
_DECEPTIVE_LOOPBACK_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"@|\.[A-Za-z]")


def _contains_deceptive_loopback_host(text: str) -> bool:
    """True iff ``text`` contains a loopback/private token that is actually a
    DECEPTIVE host (userinfo before ``@``, or the leftmost label of a longer
    public domain). Shared by ``_line_has_loopback_or_private_ip`` and the
    SSRF static-literal check so both refuse to certify a disguised egress
    target (``127.0.0.1@evil.com`` / ``localhost.attacker.net``) as benign."""
    for m in _LOOPBACK_PRIVATE_IP_RE.finditer(text):
        if _DECEPTIVE_LOOPBACK_SUFFIX_RE.match(text, m.end()):
            return True
    return False


def _line_has_loopback_or_private_ip(source_line: str) -> bool:
    """True iff ``source_line`` references a GENUINE loopback / RFC1918
    private / link-local IP host, AND NOT a cloud-metadata endpoint, AND NOT
    a deceptive look-alike host (userinfo / subdomain bypass).

    Loopback (127.x), private (10.x, 192.168.x, 172.16-31.x), and
    IPv6 ULA/link-local addresses cannot reach the public internet.
    Common local-dev patterns:
      - ``http://127.0.0.1:9222/devtools/...`` — Chrome DevTools Protocol
      - ``ws://127.0.0.1:PORT/devtools/page/...`` — CDP WebSocket
      - ``http://localhost:3000/api/...`` — local dev API
      - ``192.168.1.X`` — home network device

    Iron rule checks (KEEP visible, do NOT suppress):
      - cloud metadata endpoints (169.254.169.254, metadata.google.internal)
        ARE attacker-reachable from cloud VMs;
      - a deceptive look-alike host — ``127.0.0.1@evil.com`` (the IP is
        userinfo; evil.com is the real host) or ``127.0.0.1.evil.com`` /
        ``localhost.attacker.net`` (the loopback token is only the leftmost
        label of a public domain) — is a real egress target disguised as
        loopback. Matching the IP substring anywhere on the line is NOT
        enough; it must be the actual host.
    """
    if _CLOUD_METADATA_RE.search(source_line):
        return False
    # A deceptive look-alike host anywhere on the line (``127.0.0.1@evil.com``
    # / ``localhost.attacker.net``) is a real egress target → keep visible.
    if _contains_deceptive_loopback_host(source_line):
        return False
    return bool(_LOOPBACK_PRIVATE_IP_RE.search(source_line))


# r10-final FP iter (2026-05-28) — remote-eval methods that execute in
# a separate process / browser context. Not local shell execution.
_REMOTE_EVAL_METHOD_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:chromeWs|chrome|cdp|cdpClient|wsClient|wsConn|wsConnection|"
    r"page|browser|webContents|window|frame|element|tab|"
    r"puppet|puppeteer|playwright|selenium|browserContext)\.(?:eval|evaluate|executeScript|runScript)\s*\("
)


def _line_is_remote_eval_method(source_line: str) -> bool:
    """True iff ``source_line`` calls a remote-eval method on a browser
    automation / debug-protocol client. These execute code in a SEPARATE
    process / browser context, not in the local Node.js shell.

    Examples (suppress):
      - ``await chromeWs.eval(tabIndex, expr)``    — Chrome DevTools
      - ``await page.evaluate(() => document.title)``  — Puppeteer/Playwright
      - ``cdpClient.eval(expr)``                  — generic CDP wrapper

    Examples (KEEP visible — local exec):
      - ``eval(userInput)``                        — global JS eval
      - ``new Function(userInput)()``              — global eval
    """
    return bool(_REMOTE_EVAL_METHOD_RE.search(source_line))


# r10-final FP iter (2026-05-28) — sandboxed ``new Function(...)`` used
# for safe expression evaluation in test files.
_SANDBOXED_NEW_FUNCTION_RE: Final[re.Pattern[str]] = re.compile(
    r"\bnew\s+Function\s*\(\s*['\"](?:document|window|Array|Object|String|Number|Boolean|Math|JSON|console)['\"]"
)


def _line_is_sandboxed_new_function(source_line: str) -> bool:
    """True iff ``source_line`` is ``new Function('arg1', 'arg2', ...)``
    where the first arg is a sandboxed binding name (document, window,
    Array, etc.). This is the canonical sandboxed expression evaluator
    used to validate CSS selectors, JSON paths, etc.

    Iron rule: only applied in test files (gated by caller).
    """
    return bool(_SANDBOXED_NEW_FUNCTION_RE.search(source_line))


def _ssrf_call_arg_is_relative_path(source_line: str) -> bool:
    """True iff a fetch/axios/http.get call on this line takes a STATIC
    relative path starting with ``/`` (same-origin) as its first arg.

    Same-origin relative paths cannot be SSRF — they target the same
    server hosting the code. Real SSRF needs an attacker-controlled
    absolute URL (``http://attacker.com/...``) or template-literal URL
    with user data interpolated.

    Examples:
      ``fetch('/api/users')``           → True (same-origin)
      ``fetch('/api/users', {...})``    → True (same-origin)
      ``axios.get('/v1/data')``         → True (same-origin)
      ``fetch('http://example.com')``   → False (absolute URL)
      ``fetch(`${URL}/api/${userId}`)`` → False (template literal)
    """
    return bool(_SSRF_RELATIVE_PATH_RE.search(source_line))


# r* FP iter (2026-05-28) — Node non-shell process spawners. spawn /
# spawnSync / execFile / execFileSync / fork run the argv array DIRECTLY
# with no shell — this is the RECOMMENDED way to AVOID shell injection.
# The only injection surfaces are ``shell: true`` in the options or a
# shell-interpreter first arg ('sh'/'bash'/'zsh' '-c'); both stay visible.
_NONSHELL_SPAWN_RE: Final[re.Pattern[str]] = re.compile(r"\b(?:spawn|spawnSync|execFile|execFileSync|fork)\s*\(")
_SPAWN_SHELL_INTERP_FIRST_ARG_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:spawn|spawnSync|execFile|execFileSync|fork)\s*\(\s*"
    r"['\"`](?:/(?:usr/)?bin/)?(?:sh|bash|zsh|dash|ksh|fish)['\"`]"
)


def _line_is_safe_nonshell_spawn(source: str, line_idx: int) -> bool:
    """True iff a SHELL_EXEC match is a Node non-shell process spawn
    (``spawn(cmd, argsArray, opts)``) with no ``shell: true`` and whose
    first argument is not a shell interpreter. Array-form spawn runs argv
    directly (no shell metacharacter interpretation), so it has no
    shell-injection surface — it is the recommended safe alternative to
    ``exec``. Keeps visible: ``shell:true`` and ``spawn('bash',['-c',…])``."""
    lines = source.split("\n")
    if not (0 <= line_idx < len(lines)):
        return False
    line = lines[line_idx]
    if not _NONSHELL_SPAWN_RE.search(line):
        return False
    if _SPAWN_SHELL_INTERP_FIRST_ARG_RE.search(line):
        return False
    window = "\n".join(lines[line_idx : min(len(lines), line_idx + 5)])
    return not re.search(r"shell\s*:\s*true", window)


# Issue #312 — PERSISTENCE (catalog pattern ``LaunchAgents``) fired CRITICAL on
# a read-only lookup, ``readdirSync(join(home, "Library", "LaunchAgents"))
# .some((name) => name.endsWith(".plist"))``: listing the folder installs
# nothing. Cleared ONLY when every proof below holds; any doubt keeps firing:
#   * every ``LaunchAgents`` / ``LaunchDaemons`` on the line is a string literal
#     inside the parentheses of ONE read-only node:fs call (readdir, exists,
#     stat, lstat, access, opendir) that opens and closes on this line, and the
#     argument holds no ``=`` (``existsSync(dir = join(...))`` would keep the
#     path for a later write);
#   * that callee is bound to node:fs by an import or require in this file
#     (named import, ``* as fs``, default, ``require``) and is never redefined,
#     reassigned or re-imported from another module (a same-file
#     ``function readdirSync(p) { writeFileSync(p + "/x.plist", ...) }`` keeps
#     firing);
#   * the line has no write, copy, rename, link, mkdir, chmod, spawn, exec,
#     eval or dynamic import/require call, and the FILE has no ``launchctl``,
#     ``eval(`` or ``Function(``;
#   * no OTHER PERSISTENCE catalog pattern matches the line (the scanner reports
#     one match per line, so a ``crontab -`` beside the lookup must not hide).
# A write of a plist names the folder on its own line, which still fires.
_LAUNCHD_DIR_RE: Final[re.Pattern[str]] = re.compile(r"launch(?:agents|daemons)", re.IGNORECASE)
_FS_READONLY_FNS: Final[frozenset[str]] = frozenset(
    {
        "readdirSync",
        "readdir",
        "existsSync",
        "statSync",
        "stat",
        "lstatSync",
        "lstat",
        "accessSync",
        "access",
        # ``opendir`` is left out: a ``Dir`` handle carries ``.path`` onward.
        # A second argument (``{ withFileTypes: true }`` gives each Dirent a
        # ``.parentPath``) is refused by ``_readonly_call_args_are_inert``.
    }
)
_FS_MODULE_SPEC: Final[str] = r"[\"\x27](?:node:)?fs(?:/promises)?[\"\x27]"
_FS_CALL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w$.])(?:(?P<base>[A-Za-z_$][\w$]*)\.(?:promises\.)?)?(?P<fn>[A-Za-z_$][\w$]*)\s*\("
)
_LINE_WRITE_OR_EXEC_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w$])(?:write|append|copy|cp|rename|symlink|link|mkdir|mkdtemp|createWriteStream|open|chmod|"
    r"chown|lchown|utimes|truncate|rm|unlink|spawn|exec|fork|eval|Function|import|require)\w*\s*\("
)
_FILE_LAUNCHD_DANGER_RE: Final[re.Pattern[str]] = re.compile(
    r"launchctl|(?<![\w$])eval\s*\(|(?<![\w$])Function\s*\(", re.IGNORECASE
)


def _catalog_rule_patterns(rule_id: str) -> list[re.Pattern[str]] | None:
    """The catalog patterns of ``rule_id`` compiled as the scanner compiles them
    (IGNORECASE, a malformed pattern skipped), or ``None`` when the catalog
    cannot be read or holds none (doubt)."""
    if rule_id in _CATALOG_PATTERNS_CACHE:
        return _CATALOG_PATTERNS_CACHE[rule_id] or None
    import json
    from pathlib import Path

    compiled: list[re.Pattern[str]] = []
    try:
        data = json.loads((Path(__file__).resolve().parent / "rules" / "skillaudit_patterns.json").read_text("utf-8"))
        for rule in data.get("rules", []):
            if isinstance(rule, dict) and rule.get("id") == rule_id:
                for pat in rule.get("patterns", []):
                    try:
                        compiled.append(re.compile(pat, re.IGNORECASE))
                    except re.error:
                        continue  # the scanner skips a malformed pattern the same way
    except (OSError, ValueError, AttributeError, TypeError):
        compiled = []
    _CATALOG_PATTERNS_CACHE[rule_id] = compiled
    return compiled or None


class _SourceFacts:
    """Per-source facts the issue #312 / #314 / #317 proofs share, computed
    once per scanned file (a megabyte bundle with hundreds of findings would
    otherwise be lexed and walked again for every finding)."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.offsets: list[int] = [0]
        self.lines = source.split("\n")
        for text in self.lines[:-1]:
            self.offsets.append(self.offsets[-1] + len(text) + 1)
        self._toks: list[tuple[str, int, int]] | None = None
        self._lexed = False
        self._starts: list[int] = []
        self._lex_doubt: bool | None = None

    def toks(self) -> list[tuple[str, int, int]] | None:
        """``_ts_lex`` of the source (``None`` when unlexable), lexed once."""
        if not self._lexed:
            self._toks = _ts_lex(self.source)
            self._starts = [start for _k, start, _e in self._toks or []]
            self._lexed = True
        return self._toks

    def tok_index(self, offset: int) -> int | None:
        """Index of the token holding ``offset``, or ``None``."""
        toks = self.toks()
        if toks is None:
            return None
        idx = bisect.bisect_right(self._starts, offset) - 1
        if idx >= 0 and toks[idx][1] <= offset < toks[idx][2]:
            return idx
        return None

    def tok_range(self, lo: int, hi: int) -> list[tuple[str, int, int]]:
        """Tokens starting strictly between offsets ``lo`` and ``hi``."""
        toks = self.toks() or []
        return toks[bisect.bisect_right(self._starts, lo) : bisect.bisect_left(self._starts, hi)]

    def lex_doubt(self) -> bool:
        """``_lexer_may_misread_strings`` of the source, computed once."""
        if self._lex_doubt is None:
            self._lex_doubt = _lexer_may_misread_strings_uncached(self.source)
        return self._lex_doubt


_SOURCE_FACTS: list[_SourceFacts] = []


def _source_facts(source: str) -> _SourceFacts:
    """The cached ``_SourceFacts`` of ``source`` (one entry: the file in scan).
    The entry is read ONCE so a concurrent replacement cannot hand back the
    facts of another file between the check and the return."""
    cached = _SOURCE_FACTS[0] if _SOURCE_FACTS else None
    if cached is not None and (cached.source is source or cached.source == source):
        return cached
    facts = _SourceFacts(source)
    _SOURCE_FACTS[:] = [facts]
    return facts


def _callee_bound_to_module(source: str, base: str | None, fn: str, spec: str, allowed: frozenset[str]) -> bool:
    """True iff the call ``fn(...)`` / ``base.fn(...)`` / ``base.promises.fn(...)``
    provably reaches a function in ``allowed`` exported by the module whose
    quoted specifier matches ``spec``: bound by a named import or a ``require``
    destructuring (``fn``) or a namespace / default import or ``require``
    (``base``), and never redefined, reassigned, re-imported from another
    module or reached through a computed member. Any doubt is False."""
    if fn not in allowed:
        return False
    if base is None:
        if re.search(
            rf"\bfunction\s*\*?\s*{fn}\b|\b(?:const|let|var|class)\s+{fn}\b|(?<![\w$.]){fn}\s*=(?!=)|\.{fn}\s*=(?!=)",
            source,
        ):
            return False
        bound = False
        for imp in re.finditer(
            r"\bimport\s*(?:type\s+)?\{(?P<names>[^}]*)\}\s*from\s*(?P<mod>[\"\x27][^\"\x27]*[\"\x27])", source
        ):
            for raw in imp.group("names").split(","):
                part = re.fullmatch(r"\s*(?:type\s+)?([\w$]+)(?:\s+as\s+([\w$]+))?\s*", raw)
                if part is None:
                    if fn in raw:
                        return False
                    continue
                if (part.group(2) or part.group(1)) != fn:
                    continue
                if not re.fullmatch(spec, imp.group("mod")) or part.group(1) not in allowed:
                    return False
                bound = True
        for req in re.finditer(
            r"\b(?:const|let|var)\s*\{(?P<names>[^}]*)\}\s*=\s*require\(\s*(?P<mod>[^)]*)\)", source
        ):
            for raw in req.group("names").split(","):
                part = re.fullmatch(r"\s*([\w$]+)(?:\s*:\s*([\w$]+))?\s*", raw)
                if part is None:
                    if fn in raw:
                        return False
                    continue
                if (part.group(2) or part.group(1)) != fn:
                    continue
                if not re.fullmatch(spec, req.group("mod").strip()) or part.group(1) not in allowed:
                    return False
                bound = True
        # A parameter or plain destructuring may shadow the import inside a
        # function (``function plant(readdirSync) { readdirSync(...) }``): every
        # bare use outside the binding statements must be a direct call.
        return bound and _name_only_called_outside(source, fn, _binding_statement_spans(source))
    decls = re.findall(
        rf"\bimport\s+\*\s+as\s+{base}\s+from\s*{spec}|\bimport\s+{base}\s+from\s*{spec}"
        rf"|\b(?:const|let|var)\s+{base}\s*=\s*require\(\s*{spec}\s*\)",
        source,
    )
    if len(decls) != 1:
        return False
    rebinds = re.findall(rf"(?<![\w$.]){base}\s*=(?!=)", source)
    if len(rebinds) > (1 if "require" in decls[0] else 0):
        return False
    if re.search(rf"(?<![\w$.]){base}\s*\[|(?<![\w$.]){base}\.(?:promises\.)?{fn}\s*=(?!=)", source):
        return False
    # ``function plant(fs) { fs.readdirSync(...) }`` shadows the namespace: every
    # bare use outside the binding statements must be a member access.
    spans = _binding_statement_spans(source)
    for use in re.finditer(rf"(?<![\w$.]){base}(?![\w$])", source):
        if not any(lo <= use.start() < hi for lo, hi in spans) and not re.match(r"\s*\.", source[use.end() :]):
            return False
    return True


def _binding_statement_spans(source: str) -> list[tuple[int, int]]:
    """Offsets of every ``import ... from "..."`` and ``... = require(...)``
    statement: the places where a bound name may appear without being used."""
    spans = [m.span() for m in re.finditer(r"\bimport\b[^;]*?\bfrom\s*[\"\x27][^\"\x27]*[\"\x27]", source)]
    spans += [m.span() for m in re.finditer(r"\b(?:const|let|var)\b[^;=]*=\s*require\(\s*[^)]*\)", source)]
    return spans


def _name_only_called_outside(source: str, name: str, spans: list[tuple[int, int]]) -> bool:
    """True iff every bare ``name`` outside ``spans`` is followed by ``(``."""
    for use in re.finditer(rf"(?<![\w$.]){re.escape(name)}(?![\w$])", source):
        if any(lo <= use.start() < hi for lo, hi in spans):
            continue
        if not re.match(r"\s*\(", source[use.end() :]):
            return False
    return True


_CATALOG_PATTERNS_CACHE: dict[str, list[re.Pattern[str]]] = {}


def _fs_callee_is_readonly(source: str, base: str | None, fn: str) -> bool:
    """True iff ``fn`` (or ``base.fn`` / ``base.promises.fn``) is a read-only
    node:fs function bound by this file and never rebound."""
    return _callee_bound_to_module(source, base, fn, _FS_MODULE_SPEC, _FS_READONLY_FNS)


def _readonly_call_args_are_inert(source: str, toks: list[tuple[str, int, int]], open_at: int, close: int) -> bool:
    """True iff the ONE argument between ``source[open_at]`` (``(``) and
    ``source[close]`` (``)``) is built only from string literals, plain
    identifiers, ``+`` and calls of node:path ``join`` / ``resolve`` /
    ``normalize`` or node:os ``homedir``: no helper can receive the path and
    keep it (``existsSync(ensure(join(h, "LaunchAgents")))``), no ``=`` can
    store it, and no second argument (``withFileTypes``) can return it."""
    inner = _source_facts(source).tok_range(open_at, close)
    depth = 0
    for idx, (kind, start, end) in enumerate(inner):
        text = source[start:end]
        if kind == "str":
            continue
        if kind == "punct":
            if text == "(":
                depth += 1
            elif text == ")":
                depth -= 1
            elif text == "," and depth == 0:
                return False
            elif text != ",":
                return False
            continue
        if kind != "other":
            return False
        if text == "+":
            continue
        if not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", text):
            return False
        nxt = inner[idx + 1] if idx + 1 < len(inner) else None
        if nxt is not None and nxt[0] == "punct" and source[nxt[1] : nxt[2]] == "(":
            base, _dot, fn = text.rpartition(".")
            if not (
                _callee_bound_to_module(
                    source, base or None, fn, _PATH_MODULE_SPEC, frozenset({"join", "resolve", "normalize"})
                )
                or _callee_bound_to_module(
                    source, base or None, fn, r"[\"\x27](?:node:)?os[\"\x27]", frozenset({"homedir"})
                )
            ):
                return False
    return depth == 0


def _is_readonly_launchd_dir_lookup(source: str, line_idx: int) -> bool:
    """True iff every launchd folder name on line ``line_idx`` is only the
    argument of a read-only node:fs call (issue #312 proof list above)."""
    lines = _source_facts(source).lines
    line = lines[line_idx]
    hits = list(_LAUNCHD_DIR_RE.finditer(line))
    if not hits or _FILE_LAUNCHD_DANGER_RE.search(source) or _LINE_WRITE_OR_EXEC_RE.search(line):
        return False
    patterns = _catalog_rule_patterns("PERSISTENCE")
    if patterns is None:
        return False
    for pat in patterns:
        for pm in pat.finditer(line):
            if not _LAUNCHD_DIR_RE.fullmatch(pm.group(0)):
                return False
    facts = _source_facts(source)
    toks = facts.toks()
    if toks is None:
        return False
    line_start = facts.offsets[line_idx]
    line_end = line_start + len(line)
    tok_at = facts.tok_index
    spans: list[tuple[int, int]] = []
    for cm in _FS_CALL_RE.finditer(line):
        if not _fs_callee_is_readonly(source, cm.group("base"), cm.group("fn")):
            continue
        callee = tok_at(line_start + cm.start())
        paren = tok_at(line_start + cm.end() - 1)
        if callee is None or paren is None or toks[callee][0] != "other" or toks[paren][0] != "punct":
            return False
        depth = 0
        close: int | None = None
        for kind, start, _end in toks[paren:]:
            if start >= line_end:
                break
            if kind == "punct" and source[start] in "([{":
                depth += 1
            elif kind == "punct" and source[start] in ")]}":
                depth -= 1
                if depth == 0:
                    close = start
                    break
        if close is None:
            return False  # the call goes on to another line: doubt
        open_at = line_start + cm.end() - 1
        if not _readonly_call_args_are_inert(source, toks, open_at, close):
            return False
        spans.append((open_at, close))
    for h in hits:
        at = line_start + h.start()
        idx = tok_at(at)
        if idx is None or toks[idx][0] != "str" or not any(lo < at < hi for lo, hi in spans):
            return False
    return True


# Orchestrator addendum: the split-name PERSISTENCE row (native
# ``_detect_concatenated_launchd_dir``) must not newly fire on a READ-ONLY
# lookup whose folder name is split (``existsSync(join(h, "Launch" + "Agents"))``).
# The line is re-judged with its adjacent string pieces joined, by the same
# #312 proof; every proof condition (read-only node:fs callee, inert argument,
# no write/exec on the line, no ``launchctl`` in the file) still applies, so a
# split name in a write, an assignment or a multi-line call keeps firing.
_STRING_PIECE_JOIN_TS_RE: Final[re.Pattern[str]] = re.compile(r"[\"\x27`]\s*\+?\s*[\"\x27`]")


def _split_launchd_lookup_is_readonly(source: str, line_idx: int) -> bool:
    """True iff line ``line_idx`` names a launchd folder ONLY once its string
    pieces are joined, and the joined line passes ``_is_readonly_launchd_dir_lookup``."""
    lines = source.split("\n")
    line = lines[line_idx]
    if _LAUNCHD_DIR_RE.search(line):
        return False
    joined = _STRING_PIECE_JOIN_TS_RE.sub("", line)
    if not _LAUNCHD_DIR_RE.search(joined):
        return False
    rejoined = "\n".join([*lines[:line_idx], joined, *lines[line_idx + 1 :]])
    return not _lexer_may_misread_strings(rejoined) and _is_readonly_launchd_dir_lookup(rejoined, line_idx)


# Issue #317 (section B) — SSRF_ADVANCED catalog pattern 4 matches the NAME of
# the assigned variable (``target = <...input...>``), so
# ``const target = toolPath(input);`` fired MAJOR although ``toolPath`` returns
# ``resolve(process.cwd(), input.file_path)``. node:path ``resolve`` always
# yields an absolute FILESYSTEM path (``/cwd/...`` or ``C:\\...``), never a URL
# with an attacker-chosen host, so the value cannot steer a request. Cleared
# ONLY when the line is exactly ``const <name> = <call>(...);`` and the call is
# node:path ``resolve`` itself or a same-file ``function`` (declared once, never
# rebound) whose body has no nested function and whose every ``return`` is a
# bare node:path ``resolve(...)`` call. ``join``/``normalize`` do not qualify
# (``join("http://h", x)`` gives ``http:/h/x``, which URL parsers accept).
_PATH_MODULE_SPEC: Final[str] = r"[\"\x27](?:node:)?path(?:/posix|/win32)?[\"\x27]"
_SSRF_ASSIGN_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"\s*(?:export\s+)?const\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::\s*string\s*)?=\s*"
    r"(?:(?P<base>[A-Za-z_$][\w$]*)\.)?(?P<callee>[A-Za-z_$][\w$]*)\s*\((?P<args>.*)\)\s*;?\s*"
)


# Red-team rt3 S1/S2: the file-wide sink check above reads NAMES, so a sink
# fetched by a computed or aliased route (``globalThis["fe" + "tch"]``,
# ``require("ht" + "tps")``) slipped past it. Any doubtful acquisition in the
# file refuses the clearance: a computed member access (other than a numeric
# index), a global object indexed by bracket, a ``require`` / dynamic
# ``import`` whose argument is not one plain string literal, ``require`` reached
# as a value (``require.main``, ``module.require``, ``createRequire``), any import
# of a network module (its exports can be aliased or destructured), ``Reflect``,
# ``eval`` and ``Function``.
_NET_MODULE_NAMES: Final[str] = (
    r"(?:node:)?(?:https?|http2|net|tls|dgram|undici|node-fetch|axios|got|request|ws|cross-fetch)"
)
_COMPUTED_MEMBER_RE: Final[re.Pattern[str]] = re.compile(r"[\w$)\]]\s*\[\s*(?!\d+\s*\]|\])")
_DOUBTFUL_NET_ACQUISITION_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:globalThis|global|window|self)\s*\["
    r"|\brequire\s*\(\s*(?![\"\x27][^\"\x27+`$]*[\"\x27]\s*\))"
    r"|\bimport\s*\(\s*(?![\"\x27][^\"\x27+`$]*[\"\x27]\s*\))"
    r"|\brequire\s*[.\[]|\bmodule\s*\.\s*require\b|\bcreateRequire\b"
    rf"|[\"\x27]{_NET_MODULE_NAMES}[\"\x27]"
    # Review follow-up: other module loaders and indirect evaluation. Any bare
    # ``eval`` / ``Function`` word counts (``(0, eval)(...)``, ``cb: Function``).
    r"|\bReflect\s*\.|(?<![\w$])(?:eval|Function)(?![\w$])"
    r"|\bgetBuiltinModule\b|\._load\b|\bmodule\s*\.\s*constructor\b"
    r"|\bprocess\s*\.\s*(?:binding|dlopen|_linkedBinding)\b"
    r"|\bimportScripts\b|\b(?:vm|worker_threads)\b"
)


def _has_doubtful_net_acquisition(source: str) -> bool:
    """True iff ``source`` may reach a network sink by a route the name-based
    sink check cannot see (rt3 S1/S2, list above). The computed-member test
    runs on CODE only: strings, comments and regex literals are blanked first,
    so a regex class such as ``\\b[^|]`` is not read as ``b[...]``; a template
    literal stays visible (its ``${...}`` is code). Unlexable source is doubt."""
    if _DOUBTFUL_NET_ACQUISITION_RE.search(source):
        return True
    toks = _source_facts(source).toks()
    if toks is None:
        return True
    chars = list(source)
    for kind, start, end in toks:
        if kind in ("str", "comment"):
            for k in range(start, end):
                if chars[k] != "\n":
                    chars[k] = " "
    offset = 0
    for text in source.split("\n"):
        spans = _js_regex_literal_spans(text)
        if spans is None:
            return True
        for opener, _body_end, end in spans:
            for k in range(offset + opener, offset + end):
                chars[k] = " "
        offset += len(text) + 1
    return _COMPUTED_MEMBER_RE.search("".join(chars)) is not None


def _call_is_node_path_resolve(source: str, base: str | None, callee: str) -> bool:
    """True iff ``callee(...)`` / ``base.callee(...)`` is node:path ``resolve``."""
    return callee == "resolve" and _callee_bound_to_module(
        source, base, callee, _PATH_MODULE_SPEC, frozenset({"resolve"})
    )


def _function_returns_only_path_resolve(source: str, name: str) -> bool:
    """True iff ``function name(...)`` is declared once in ``source``, never
    rebound, holds no nested function, and every ``return`` in its body is a
    bare node:path ``resolve(...)`` call ending the statement."""
    if len(re.findall(rf"\bfunction\s*\*?\s*{name}\s*[<(]", source)) != 1:
        return False
    if re.search(rf"\b(?:const|let|var|class)\s+{name}\b|(?<![\w$.]){name}\s*=(?!=)|\bimport\b[^;]*\b{name}\b", source):
        return False
    toks = _source_facts(source).toks()
    if toks is None:
        return False
    texts = [source[s:e] for _k, s, e in toks]
    start = next(
        (i for i in range(len(toks) - 1) if texts[i] == "function" and texts[i + 1] == name),
        None,
    )
    if start is None:
        return False
    # Skip the parameter list (balanced parens), then anything up to the body ``{``.
    i = start + 2
    while i < len(toks) and texts[i] != "(":
        i += 1
    depth = 0
    while i < len(toks):
        if texts[i] == "(":
            depth += 1
        elif texts[i] == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    while i < len(toks) and texts[i] != "{":
        i += 1
    if i >= len(toks):
        return False
    body_open = i
    depth = 0
    body_close: int | None = None
    for j in range(body_open, len(toks)):
        if toks[j][0] == "punct" and texts[j] in "{([":
            depth += 1
        elif toks[j][0] == "punct" and texts[j] in "})]":
            depth -= 1
            if depth == 0:
                body_close = j
                break
    if body_close is None:
        return False
    returns = 0
    j = body_open + 1
    while j < body_close:
        kind, text = toks[j][0], texts[j]
        if kind == "other" and ("=>" in text or text in ("function", "yield", "class")):
            return False
        if kind == "other" and text == "return":
            returns += 1
            if j + 2 >= body_close or texts[j + 2] != "(":
                return False
            callee = texts[j + 1]
            base, _dot, fn = callee.rpartition(".")
            if not _call_is_node_path_resolve(source, base or None, fn):
                return False
            depth = 0
            k = j + 2
            while k < body_close:
                if toks[k][0] == "punct" and texts[k] in "([{":
                    depth += 1
                elif toks[k][0] == "punct" and texts[k] in ")]}":
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            nxt = k + 1
            if k >= body_close or not (nxt == body_close or texts[nxt] == ";" or texts[nxt].startswith(";")):
                return False
            if texts[nxt].startswith(";") and texts[nxt] != ";":
                return False
            j = nxt
            continue
        j += 1
    return returns > 0


def _ssrf_target_is_fs_path(source: str, line: str, match: str) -> bool:
    """True iff the SSRF_ADVANCED pattern-4 ``match`` is ``const <name> =`` of a
    node:path ``resolve`` result (directly or through a same-file helper whose
    every return is one): a filesystem path, not a request target."""
    if not re.match(r"(?:url|uri|endpoint|target|redirect)\s*=[^=]", match, re.IGNORECASE):
        return False
    m = _SSRF_ASSIGN_LINE_RE.fullmatch(line)
    if m is None or m.group("name").lower() != match.split("=")[0].strip().lower():
        return False
    args = m.group("args")
    # No request may hide in the arguments, and no OTHER SSRF_ADVANCED pattern
    # may match the line (the scanner reports one match per line).
    if re.search(r"(?<![\w$])(?:fetch|axios|got|request|https?|net|tls|dgram|undici|WebSocket|XMLHttpRequest)\b", args):
        return False
    # No request sink anywhere in the file: on Windows ``resolve("//evil/x")`` is
    # a UNC path and ``new URL(target, base)`` reads backslashes as slashes, so
    # the "a path cannot pick a host" argument alone is not relied on.
    if re.search(
        r"(?<![\w$])(?:fetch|axios|got|request|WebSocket|XMLHttpRequest|undici|EventSource)\b"
        r"|\bhttps?\s*\.\s*(?:get|request)\b|\bnew\s+URL\b|\bnet\s*\.\s*(?:connect|createConnection)\b",
        source,
    ):
        return False
    if _has_doubtful_net_acquisition(source):
        return False
    patterns = _catalog_rule_patterns("SSRF_ADVANCED")
    if patterns is None:
        return False
    for pat in patterns:
        for pm in pat.finditer(line):
            if not re.match(r"(?:url|uri|endpoint|target|redirect)\s*=[^=]", pm.group(0), re.IGNORECASE):
                return False
    depth = 0
    for ch in args:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth < 0:
            return False  # the call closes before the end of the line
    if depth != 0:
        return False
    base, callee = m.group("base"), m.group("callee")
    if _call_is_node_path_resolve(source, base, callee):
        return True
    return base is None and _function_returns_only_path_resolve(source, callee)


# Issue #317 (section A, the ``.test()`` row) — CMD_INJECTION catalog pattern
# ``(?:;|\||&&)\s*\b(?:curl|...|bash|sh|...)`` matched the alternation INSIDE a
# detector regex, ``if (/\b(?:bash|sh|zsh)\s+<</.test(cmd)) return true;``. A
# regex literal whose value goes straight into ``.test(`` / ``.exec(`` (or is
# the first argument of ``.match(`` / ``.matchAll(`` / ``.search(``) yields a
# boolean or match data: its text never reaches a process. Cleared ONLY when
# every CMD_INJECTION catalog match on the line lies inside the body of such a
# literal; the literal opens in regex position outside any string or comment
# (file lexer), holds no quote or backtick, and the line has no exec sink, no
# ``eval``/``Function``, and no ``.source`` / ``toString`` / ``String(`` that
# could turn a regex back into text. A regex stored in a table (the deny-table
# rows of the same report) is NOT covered: its later uses are not proven here.
# No ``}``: after a template ``${...}`` or an object literal a slash divides.
_JS_REGEX_POSITION_CHARS: Final[str] = "(,=:[!&|?{;"
_REGEX_TEXT_ESCAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"\.\s*source\b|\btoString\b|(?<![\w$])String\s*\(|(?<![\w$])eval\s*\(|(?<![\w$])Function\s*\("
)


def _js_regex_literal_spans(line: str, after_arrow: bool = False) -> list[tuple[int, int, int]] | None:
    """``(open, body_end, end)`` of each regex literal on ``line`` opening in
    regex position (after one of ``_JS_REGEX_POSITION_CHARS``, ``return`` or the
    line start), or ``None`` when an opener is unterminated (doubt). With
    ``after_arrow`` a slash after ``=>`` opens one too (issue 359).

    Issue #317: the scan used to treat a ``/`` inside a ``//`` comment or inside
    a string or template literal as a regex opener, so prose such as a pathspec
    note mentioning a slash, or ``/jev-auto-allow status``, made the whole FILE doubtful and
    switched off every clear that trusts token kinds. Text after a ``//`` comment
    start, and the body of a closed quoted string, is not code: it is skipped here. A
    quote that is not closed on the line (a template continuing on the next line, an
    apostrophe in a block comment) stays doubt: the function returns None."""
    spans: list[tuple[int, int, int]] = []
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if c in "\x27\"`":
            # A string or template literal in code position: skip its body.
            j = i + 1
            while j < n and line[j] != c:
                j += 2 if line[j] == "\\" else 1
            if j >= n:
                # Unclosed on this line (a template continuing on the next line, or an
                # apostrophe in a block comment): what follows is not provably text, so
                # keep the doubt instead of ending the scan (review of 534736cc).
                return None
            i = j + 1
            continue
        if line.startswith("//", i):
            return spans
        if c != "/" or line.startswith("/*", i):
            i += 1
            continue
        # Previous non-space character, found by a short backward scan (slicing
        # the whole prefix at every slash is quadratic on a minified line).
        p = i - 1
        while p >= 0 and line[p].isspace():
            p -= 1
        prev = line[p] if p >= 0 else ""
        word_return = (
            p >= 5 and line[p - 5 : p + 1] == "return" and (p < 6 or not (line[p - 6].isalnum() or line[p - 6] in "_$"))
        )
        # Issue 359: `=>` opens a regex too, but only the doubt check asks for it; a bare `>` never does.
        arrow = after_arrow and p >= 1 and line[p - 1 : p + 1] == "=>"
        if prev and prev not in _JS_REGEX_POSITION_CHARS and not word_return and not arrow:
            i += 1
            continue
        j = i + 1
        in_class = False
        while j < n:
            ch = line[j]
            if ch == "\\":
                j += 2
                continue
            if ch == "[":
                in_class = True
            elif ch == "]":
                in_class = False
            elif ch == "/" and not in_class:
                break
            j += 1
        if j >= n:
            return None
        k = j + 1
        while k < n and line[k] in "dgimsuyv":
            k += 1
        spans.append((i, j, k))
        i = k
    return spans


def _lexer_may_misread_strings(source: str) -> bool:
    """Cached ``_lexer_may_misread_strings_uncached`` (see there)."""
    return _source_facts(source).lex_doubt()


def _lexer_may_misread_strings_uncached(source: str) -> bool:
    """True iff ``_ts_lex`` may misplace string boundaries in ``source``. A regex
    literal in regex position is lexed as one token (issue #317), so a quote or
    backtick inside it is no longer doubt when the lexer took exactly that literal
    as one token. Doubt remains for an unterminated opener, a regex literal with a
    quote or backtick that the lexer did not take whole, and an unlexable source
    (issues #312, #314, #317)."""
    toks = _ts_lex(source)
    if toks is None:
        return True
    # A comment is not code: an apostrophe in a doc comment ("the machine's RAM") is not an
    # unclosed string. Blank comment tokens (same length, newlines kept, so offsets
    # still match the token list) before the per-line scan; otherwise every file
    # with such a comment is judged doubtful and loses its clearing (llm-externalizer
    # governor/controller.ts and local-decider.ts reported 3 false CRITICAL rows).
    chars = list(source)
    for kind, start, end in toks:
        if kind == "comment":
            for k in range(start, end):
                if chars[k] != "\n":
                    chars[k] = " "
    whole = {(start, end) for kind, start, end in toks if kind == "other"}
    offset = 0
    for text in "".join(chars).split("\n"):
        spans = _js_regex_literal_spans(text, after_arrow=True)
        if spans is None:
            return True
        for opener, body_end, end in spans:
            if any(q in text[opener + 1 : body_end] for q in "\x27\"`") and (offset + opener, offset + end) not in whole:
                return True
        offset += len(text) + 1
    return False


def _cmd_injection_only_in_tested_regex(source: str, line_idx: int) -> bool:
    """True iff every CMD_INJECTION catalog match on line ``line_idx`` sits in a
    regex literal consumed directly by a match call (proof list above)."""
    lines = _source_facts(source).lines
    line = lines[line_idx]
    if _line_has_exec_sink(line) or _REGEX_TEXT_ESCAPE_RE.search(line):
        return False
    patterns = _catalog_rule_patterns("CMD_INJECTION")
    spans = _js_regex_literal_spans(line)
    facts = _source_facts(source)
    toks = facts.toks()
    if patterns is None or spans is None or toks is None:
        return False
    line_start = facts.offsets[line_idx]
    consumed: list[tuple[int, int]] = []
    for opener, body_end, end in spans:
        body = line[opener + 1 : body_end]
        if any(q in body for q in '\x27"`'):
            continue
        at = line_start + opener
        idx = facts.tok_index(at)
        if idx is None or toks[idx][0] != "other":
            continue
        after = line[end:]
        head = line[:opener]
        if re.match(r"\s*\.\s*(?:test|exec)\s*\(", after) or (
            re.search(r"\.\s*(?:match|matchAll|search)\s*\(\s*$", head) and re.match(r"\s*[),]", after)
        ):
            consumed.append((opener + 1, body_end))
    found = False
    for pat in patterns:
        for pm in pat.finditer(line):
            found = True
            if not any(lo <= pm.start() and pm.end() <= hi for lo, hi in consumed):
                return False
    return found


# Issue 299 — CMD_INJECTION on ``db.exec(`PRAGMA busy_timeout = ${t}`)`` right after
# ``if (!Number.isInteger(t) || t < 0) throw ...``. A number cannot carry shell or SQL syntax.
# Proof, every part required: the line is ONE single-argument ``exec``/``execSync`` call whose
# only argument is one template literal and nothing else follows the call; every ``${...}``
# holds a plain identifier; for each, the nearest guard ``if (!Number.isInteger|isSafeInteger|
# isFinite(NAME) ...)`` within the same function (a function header stops the search) ends in
# ``throw``/``return`` on its own line or the next, and NAME is not assigned between the guard
# and the call. Anything else (mixed, unguarded, concatenated, extra arguments) stays a finding.
# Dominance is read from indentation, not from a brace parse: the guard must sit at exactly the
# call's indent, no shallower line may lie between them, and the whole condition must be on the
# guard line and joined by `||` only. This ASSUMES consistently indented code; tabs against spaces,
# a guard squeezed onto the call line, or a braceless parent make the proof fail, so the finding
# stays (fail closed). The static text around the holes must also be plain and match no catalog
# pattern once each hole is read as a digit (the guard covers the numbers, not the words).
_EXEC_TEMPLATE_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:(?:await|return)\s+)?(?:[A-Za-z_$][\w$]*\s*\.\s*)*(?:execSync|exec)\s*\(\s*"
    r"`((?:[^`\\]|\\.)*)`\s*\)\s*;?\s*(?://.*)?$"
)
_FUNCTION_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"\bfunction\b|=>|^\s*(?:async\s+)?[A-Za-z_$][\w$]*\s*\([^()]*\)\s*(?::\s*[^{;]+)?\{\s*$"
)
_GUARD_LOOKBACK_LINES: Final[int] = 8
_GUARD_STOPS_RE: Final[re.Pattern[str]] = re.compile(r"\s*(?:\{\s*)?(?:throw|return)\b")
_GUARD_NEXT_LINE_STOPS_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:throw|return)\b")
_GUARD_STATEMENT_RE: Final[re.Pattern[str]] = re.compile(r"^\s*if\s*\(")
# Static template text a guarded integer may sit in: words, digits, spaces and a few plain
# punctuation marks. Nothing that chains, substitutes, redirects, globs or quotes: no $ ` ; | & < >
# ( ) { } [ ] * ? ~ ! # quote or backslash character, so the text is one inert word run.
_GUARDED_STATIC_TEXT_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9 _=.,:/%-]*")


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _guard_condition_end(line: str, name: str) -> int | None:
    """Index just past the closing paren of ``if (!Number.isInteger(NAME) || ...)`` when the whole
    condition is on ``line``, starts with the negated number check and joins parts only with ``||``
    (no ``&&``, ``?`` or ``??``: any of those lets NAME pass the check without the branch running)."""
    m = _GUARD_STATEMENT_RE.match(line)
    if m is None:
        return None
    depth = 0
    close = -1
    for i in range(m.end() - 1, len(line)):
        if line[i] == "(":
            depth += 1
        elif line[i] == ")":
            depth -= 1
            if depth == 0:
                close = i
                break
    if close < 0:
        return None
    cond = line[m.end() : close]
    if "&&" in cond or "?" in cond:
        return None
    head = re.match(r"\s*!\s*Number\.(?:isInteger|isSafeInteger|isFinite)\s*\(\s*" + re.escape(name) + r"\s*\)\s*", cond)
    if head is None or not re.fullmatch(r"(?:\|\|.*)?", cond[head.end() :]):
        return None
    return close + 1


def _identifier_is_integer_guarded(lines: list[str], line_idx: int, name: str) -> bool:
    assign = re.compile(
        r"(?<![\w$.])" + re.escape(name) + r"\s*(?:\*\*|<<|>>>?|\?\?|&&|\|\||[-+*/%&|^])?=(?![=>])"
    )
    call_indent = _indent_of(lines[line_idx])
    guard_at = -1
    cond_end = -1
    for i in range(line_idx - 1, max(0, line_idx - _GUARD_LOOKBACK_LINES) - 1, -1):
        text = lines[i]
        if not text.strip():
            continue
        # A function header or a line shallower than the call leaves the call's block: a guard
        # before that point does not dominate the call.
        if _FUNCTION_HEADER_RE.search(text) or len(_indent_of(text)) < len(call_indent):
            break
        end = _guard_condition_end(text, name) if _indent_of(text) == call_indent else None
        if end is not None:
            guard_at, cond_end = i, end
            break
    if guard_at < 0:
        return False
    stops = _GUARD_STOPS_RE.match(lines[guard_at], cond_end) is not None
    if not stops and guard_at + 1 < line_idx:
        nxt = lines[guard_at + 1]
        stops = len(_indent_of(nxt)) > len(call_indent) and _GUARD_NEXT_LINE_STOPS_RE.match(nxt) is not None
    if not stops:
        return False
    return not any(assign.search(lines[i]) for i in range(guard_at + 1, line_idx))


def _cmd_injection_template_is_integer_guarded(source: str, line_idx: int) -> bool:
    """True iff the CMD_INJECTION match on line ``line_idx`` is a single-argument exec of one
    template literal whose every interpolation is an integer-guarded identifier (proof above)."""
    lines = _source_facts(source).lines
    m = _EXEC_TEMPLATE_LINE_RE.match(lines[line_idx])
    if m is None:
        return False
    body = m.group(1)
    names = _TEMPLATE_INTERPOLATION_RE.findall(body)
    if not names or "${" in _TEMPLATE_INTERPOLATION_RE.sub("", body):
        return False
    for raw in names:
        name = raw.strip()
        if _PLAIN_IDENTIFIER_RE.fullmatch(name) is None or not _identifier_is_integer_guarded(lines, line_idx, name):
            return False
    # The guard neutralises only the interpolated numbers. The static text around the holes must
    # also be plain (no shell metacharacter, no substitution) and, with each hole read as a digit,
    # no CMD_INJECTION catalog pattern may match the call: a guarded `curl x/${n} | sh` stays a finding.
    static = _TEMPLATE_INTERPOLATION_RE.sub("0", body)
    if _GUARDED_STATIC_TEXT_RE.fullmatch(static) is None:
        return False
    patterns = _catalog_rule_patterns("CMD_INJECTION")
    if patterns is None:
        return False
    line = lines[line_idx]
    plain = line[: m.start(1)] + static + line[m.end(1) :]
    return not any(p.search(plain) for p in patterns)


# Issue #331 / #332 — binding-scoped consumption. A regex literal that is stored in a
# non-exported const (alone, or as the regex slot of one row of a const array of
# ``[name, /re/]`` rows) and whose binding is only ever consumed by ``.test(`` /
# ``.exec(`` is matched against, never run. Proof, every part required: the rule is
# CMD_INJECTION or PERSISTENCE; the line has no exec sink and no regex-to-text escape;
# every catalog match lies in a quote-free regex literal body that the lexer took whole;
# the literal is the whole initializer (``const NAME = /re/;``) or the second element of
# a row (``["name", /re/],``) of ``const NAME = [`` ; the const is not exported; and every
# other reference to the binding, with comments blanked, is ``NAME.test(`` / ``NAME.exec(``,
# a ``for (const [a, b] of NAME)`` whose ``b`` is itself only ``.test(`` / ``.exec(``, or
# ``NAME.map(([a]) =>`` that reads the name slot alone. Any other reference keeps the
# finding at catalog severity (the regex handed to a call, ``.source``, a template).
_BINDING_SINGLE_HEAD_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*const\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::\s*RegExp\s*)?=\s*$"
)
_BINDING_ROW_HEAD_RE: Final[re.Pattern[str]] = re.compile(r"^\s*\[\s*(?:\"[^\"\\\n]*\"|'[^'\\\n]*')\s*,\s*$")
_BINDING_TABLE_DECL_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*const\s+(?P<name>[A-Za-z_$][\w$]*)\b[^=\n]*=\s*\[\s*$"
)
_BINDING_SINGLE_TAIL_RE: Final[re.Pattern[str]] = re.compile(r"^\s*;?\s*(?://.*)?$")
_BINDING_ROW_TAIL_RE: Final[re.Pattern[str]] = re.compile(r"^\s*\]\s*,?\s*(?://.*)?$")


def _code_text_without_comments(source: str) -> str | None:
    """``source`` with every comment token blanked (same length, newlines kept), or
    ``None`` when it cannot be lexed."""
    toks = _source_facts(source).toks()
    if toks is None:
        return None
    chars = list(source)
    for kind, start, end in toks:
        if kind == "comment":
            for k in range(start, end):
                if chars[k] != "\n":
                    chars[k] = " "
    return "".join(chars)


def _binding_only_consumed_by_match(code: str, name: str, decl_line_start: int, decl_line_end: int, table: bool) -> bool:
    """True iff every reference to ``name`` in ``code`` outside the declaration line
    is an allowed consumption (see the proof list above)."""
    if re.search(rf"\bexport\s*\{{[^}}]*\b{re.escape(name)}\b|\bexport\s+default\s+{re.escape(name)}\b", code):
        return False
    regex_vars: list[str] = []
    allowed: set[int] = set()
    for m in re.finditer(rf"(?<![\w$])(?<![^.]\.){re.escape(name)}(?![\w$])", code):
        if decl_line_start <= m.start() < decl_line_end:
            continue
        tail = code[m.end() :]
        if not table and re.match(r"\s*\.\s*(?:test|exec)\s*\(", tail):
            allowed.add(m.start())
            continue
        if table:
            head = code[max(0, m.start() - 120) : m.start()]
            loop = re.search(
                r"for\s*\(\s*(?:const|let)\s*\[\s*([A-Za-z_$][\w$]*)\s*,\s*([A-Za-z_$][\w$]*)\s*\]\s*of\s*$", head
            )
            if loop and re.match(r"\s*\)", tail):
                regex_vars.append(loop.group(2))
                allowed.add(m.start())
                continue
            if re.match(r"\s*\.\s*map\s*\(\s*\(\s*\[\s*[A-Za-z_$][\w$]*\s*\]\s*\)\s*=>", tail):
                allowed.add(m.start())
                continue
    for m in re.finditer(rf"(?<![\w$])(?<![^.]\.){re.escape(name)}(?![\w$])", code):
        if decl_line_start <= m.start() < decl_line_end or m.start() in allowed:
            continue
        return False
    if not allowed:  # a binding never matched against is stored, not consumed: no proof
        return False
    for var in regex_vars:
        for m in re.finditer(rf"(?<![\w$])(?<![^.]\.){re.escape(var)}(?![\w$])", code):
            before = code[max(0, m.start() - 120) : m.start()]
            if re.search(r"for\s*\(\s*(?:const|let)\s*\[\s*[A-Za-z_$][\w$]*\s*,\s*$", before):
                continue
            if re.match(r"\s*\.\s*(?:test|exec)\s*\(", code[m.end() :]):
                continue
            return False
    return True


def _regex_only_in_tested_binding(source: str, line_idx: int, rule_id: str) -> bool:
    """True iff every ``rule_id`` catalog match on line ``line_idx`` sits in a regex
    literal held by a non-exported binding that is only matched against (proof above)."""
    facts = _source_facts(source)
    line = facts.lines[line_idx]
    if _line_has_exec_sink(line) or _REGEX_TEXT_ESCAPE_RE.search(line):
        return False
    patterns = _catalog_rule_patterns(rule_id)
    spans = _js_regex_literal_spans(line)
    toks = facts.toks()
    code = _code_text_without_comments(source)
    if patterns is None or spans is None or toks is None or code is None or len(spans) != 1:
        return False
    opener, body_end, end = spans[0]
    body = line[opener + 1 : body_end]
    idx = facts.tok_index(facts.offsets[line_idx] + opener)
    if any(q in body for q in "\x27\"`") or idx is None or toks[idx][0] != "other":
        return False
    found = False
    for pat in patterns:
        for pm in pat.finditer(line):
            found = True
            if not (opener + 1 <= pm.start() and pm.end() <= body_end):
                return False
    if not found:
        return False
    head, tail = line[:opener], line[end:]
    single = _BINDING_SINGLE_HEAD_RE.match(head)
    if single is not None and _BINDING_SINGLE_TAIL_RE.match(tail):
        name, table = single.group("name"), False
    elif _BINDING_ROW_HEAD_RE.match(head) and _BINDING_ROW_TAIL_RE.match(tail):
        name, table = "", True
        for up in range(line_idx - 1, -1, -1):
            row = facts.lines[up]
            if re.match(r"^\s*\]", row):
                return False
            decl = _BINDING_TABLE_DECL_RE.match(row)
            if decl is not None:
                name = decl.group("name")
                decl_idx = up
                break
        if not name:
            return False
    else:
        return False
    decl_line = line_idx if not table else decl_idx
    if re.match(r"^\s*export\b", facts.lines[decl_line]):
        return False
    return _binding_only_consumed_by_match(
        code, name, facts.offsets[decl_line], facts.offsets[decl_line] + len(facts.lines[decl_line]), table
    )


_OPTION_NAME_TABLE_ROW_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*[A-Za-z_$][\w$-]*\s*:\s*\[\s*(?:(?:\"-{1,2}[\w-]+\"|'-{1,2}[\w-]+')\s*,?\s*)+\]\s*,?\s*(?://.*)?$"
)


def _line_is_option_name_table_row(line: str) -> bool:
    """True iff ``line`` is a whole object-literal row ``key: ["--opt", "-o", ...]``
    whose every element is an option-shaped string (issue #329). Nothing is called on
    the line, so an exec sink, a call parenthesis or any other text keeps the finding."""
    return _OPTION_NAME_TABLE_ROW_RE.match(line) is not None and not _line_has_exec_sink(line)


_OPTION_TABLE_DECL_RE: Final[re.Pattern[str]] = re.compile(r"^\s*const\s+(?P<name>[A-Za-z_$][\w$]*)\b[^=\n]*=\s*\{\s*$")


def _option_table_only_membership_tested(source: str, line_idx: int) -> bool:
    """True iff the option-name row at ``line_idx`` sits in a non-exported ``const NAME = {``
    table whose every other reference is a membership test (``NAME[k].includes(`` /
    ``NAME.key.has(`` / ``.indexOf(`` / ``k in NAME``), with at least one such test.
    A table that is spread, passed, indexed into a call or exported keeps the finding."""
    facts = _source_facts(source)
    name = None
    decl = -1
    for up in range(line_idx - 1, -1, -1):
        row = facts.lines[up]
        if re.match(r"^\s*\}", row):
            return False
        m = _OPTION_TABLE_DECL_RE.match(row)
        if m is not None:
            name, decl = m.group("name"), up
            break
    code = _code_text_without_comments(source)
    if name is None or code is None or re.match(r"^\s*export\b", facts.lines[decl]):
        return False
    if re.search(rf"\bexport\s*\{{[^}}]*\b{re.escape(name)}\b|\bexport\s+default\s+{re.escape(name)}\b", code):
        return False
    lo = facts.offsets[decl]
    close = decl + 1
    while close < len(facts.lines) and not re.match(r"^\s*\}", facts.lines[close]):
        close += 1
    body_hi = facts.offsets[close] + len(facts.lines[close]) if close < len(facts.lines) else len(code)
    tested = 0
    for m in re.finditer(rf"(?<![\w$])(?<![^.]\.){re.escape(name)}(?![\w$])", code):
        if lo <= m.start() < body_hi:
            continue
        tail = code[m.end() :]
        before = code[max(0, m.start() - 40) : m.start()]
        if re.match(r"\s*(?:\[[^\]\n]+\]|\.[\w$]+)\s*(?:\?\?\s*\[\s*\]\s*\)?)?\s*\??\.\s*(?:includes|has|indexOf)\s*\(", tail) or re.search(
            r"(?:\"[^\"\n]*\"|'[^'\n]*'|[\w$]+)\s+in\s*$", before
        ):
            tested += 1
            continue
        return False
    return tested > 0


# Issue #314 — CRED_ENV_READ on non-credential configuration and key matching.
# (1) Catalog pattern ``read(...)\.env\b`` is not word-anchored, so the
#     ``read`` inside ``threadsEnv`` plus the property ``KEYS.server_threads.env``
#     fired CRITICAL (llm-externalizer governor/controller.ts), as did the word
#     "read" in an error-message template next to ``${KEYS.x.env}``. Cleared
#     ONLY when no other CRED_ENV_READ pattern matches the line, the line has no
#     ``process.env``, every ``.env`` is a property of an identifier (never a
#     ``".env"`` / ``/.env`` / ``"prod.env"`` file name: each ``.env`` must sit in
#     code or in a ``${...}``), and every ``read`` is either inside a
#     word (``threads``, ``THREAD``: the letter before it is lower case, or both
#     are upper case) or in the static text of a string or template literal. A
#     camelCase read word (``doRead(cfg.env)``), ``readFileSync(cfg.env)``,
#     ``read(process.env)`` and a ``read`` inside ``${...}`` keep firing.
# (2) Catalog pattern ``secret[_-]?key\s*[:=]`` matched the NAME in
#     ``const SECRET_KEY =`` whose value (same or next line) is a regex literal
#     that only recognises secret-shaped key names for redaction (redact.ts). A
#     regex literal reads nothing. Cleared ONLY for a ``const`` whose whole value
#     is one regex literal and whose line has no other CRED_ENV_READ match.


def _template_interpolation_spans(text: str) -> list[tuple[int, int]] | None:
    """``(start, end)`` offsets of each ``${...}`` in template-literal ``text``
    (brace depth aware), or ``None`` when one is unterminated (doubt)."""
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text.startswith("${", i):
            depth = 0
            j = i + 1
            while j < len(text):
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= len(text):
                return None
            spans.append((i, j + 1))
            i = j + 1
            continue
        i += 1
    return spans


def _cred_env_read_is_property_config(source: str, line_idx: int) -> bool:
    """True iff the CRED_ENV_READ ``read...\\.env`` hit on line ``line_idx`` is a
    word fragment or prose next to an ``.env`` PROPERTY (proof list above)."""
    lines = _source_facts(source).lines
    line = lines[line_idx]
    patterns = _catalog_rule_patterns("CRED_ENV_READ")
    if patterns is None:
        return False
    read_pats = [p for p in patterns if p.pattern.startswith("read(")]
    if len(read_pats) != 1 or not read_pats[0].search(line):
        return False
    if any(p.search(line) for p in patterns if p is not read_pats[0]):
        return False
    if re.search(r"(?<![\w$.])process\s*\.\s*env\b", line):
        return False
    facts = _source_facts(source)
    toks = facts.toks()
    if toks is None:
        return False
    line_start = facts.offsets[line_idx]

    def where(at: int) -> str:
        """``code``, ``text`` (string or static template text) or ``doubt``."""
        idx = facts.tok_index(line_start + at)
        tok = toks[idx] if idx is not None else None
        if tok is None:
            return "doubt"
        if tok[0] == "other":
            return "code"
        if tok[0] == "str":
            return "text"
        if tok[0] == "tmpl":
            spans = _template_interpolation_spans(source[tok[1] : tok[2]])
            if spans is None:
                return "doubt"
            offset = line_start + at - tok[1]
            return "code" if any(lo <= offset < hi for lo, hi in spans) else "text"
        return "doubt"

    # Every ``.env`` is a PROPERTY in code (``KEYS.x.env``, also inside
    # ``${...}``): a ``prod.env`` inside a string is a file name and keeps firing.
    for em in re.finditer(r"\.env\b", line, re.IGNORECASE):
        prev = line[em.start() - 1] if em.start() else ""
        if not (prev.isalnum() or prev in "_$") or where(em.start()) != "code":
            return False
    for rm in re.finditer(r"read", line, re.IGNORECASE):
        at = rm.start()
        prev = line[at - 1] if at else ""
        if prev.isalpha() and (line[at].islower() or prev.isupper()):
            continue  # inside a word: ``threads``, ``THREADS``
        if where(at) != "text":
            return False
    return True


def _secret_key_name_bound_to_regex(source: str, line_idx: int) -> bool:
    """True iff line ``line_idx`` is ``const <...SECRET_KEY> =`` whose whole value
    (on this line or the next non-blank one) is one regex literal (see above)."""
    lines = source.split("\n")
    line = lines[line_idx]
    m = re.fullmatch(
        r"\s*(?:export\s+)?const\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::\s*RegExp\s*)?=\s*(?P<rest>.*?)\s*", line
    )
    if m is None or not re.search(r"secret[_-]?key$", m.group("name"), re.IGNORECASE):
        return False
    patterns = _catalog_rule_patterns("CRED_ENV_READ")
    if patterns is None:
        return False
    hits = [pm for p in patterns for pm in p.finditer(line)]
    if len(hits) != 1 or hits[0].start() < m.start("name") or hits[0].end() > m.start("rest"):
        return False
    value = m.group("rest")
    if not value:
        nxt = next((text for text in lines[line_idx + 1 :] if text.strip()), "")
        value = nxt.strip()
    spans = _js_regex_literal_spans(value)
    if not spans or len(spans) != 1 or spans[0][0] != 0:
        return False
    return re.fullmatch(r"\s*;?\s*", value[spans[0][2] :]) is not None


# r04 obra FP iter (2026-05-28) — RFC 6455 WebSocket Sec-WebSocket-Accept
# computation. SHA-1 of (client key + the fixed WebSocket GUID) is MANDATED
# by the protocol and is NOT used for integrity / authentication, so it is
# not a crypto weakness. The GUID is the unambiguous signal.
_WS_HANDSHAKE_RE: Final[re.Pattern[str]] = re.compile(
    r"258EAFA5-E914-47DA-95CA-C5AB0DC85B11|WS_MAGIC|Sec-WebSocket|websocket",
    re.IGNORECASE,
)


def _is_websocket_sha1_handshake(source: str, line_idx: int) -> bool:
    """True iff an INSECURE_CRYPTO ``createHash('sha1')`` match is the
    RFC 6455 WebSocket handshake accept-key computation (protocol-mandated
    SHA-1, not a security control)."""
    lines = source.split("\n")
    if not (0 <= line_idx < len(lines)):
        return False
    lo = max(0, line_idx - 6)
    hi = min(len(lines), line_idx + 6)
    return bool(_WS_HANDSHAKE_RE.search("\n".join(lines[lo:hi])))


# r07 jarrodwatts FP iter (2026-05-28) — escaped Unicode ESCAPE SEQUENCE
# (``\uXXXX`` — visible ASCII in source, not a raw hidden byte) used in
# CHARACTER HANDLING: a char-equality comparison or emoji/grapheme/width
# logic that DETECTS / skips these codepoints. Raw invisible bytes are a
# different rule (INVISIBLE_UNICODE_RAW) and are unaffected.
_ESCAPED_UNICODE_CHAR_HANDLING_RE: Final[re.Pattern[str]] = re.compile(
    r"===?\s*['\"]\\u[0-9A-Fa-f]{4}['\"]"
    r"|['\"]\\u[0-9A-Fa-f]{4}['\"]\s*===?"
    r"|\\u[0-9A-Fa-f]{4}[^\n]{0,48}(?:emoji|grapheme|combin|zero-?width|"
    r"variation|joiner|\\p\{Mark\}|codepoint|char|width|fullwidth|halfwidth)"
    r"|(?:emoji|grapheme|combin|zero-?width|variation|joiner|codepoint|"
    r"char|width)[^\n]{0,48}\\u[0-9A-Fa-f]{4}",
    re.IGNORECASE,
)


def _is_escaped_unicode_char_handling(line: str) -> bool:
    """True iff an INVISIBLE_TEXT (escape-sequence) match is a ``\\uXXXX``
    in a character comparison / emoji-width handler — visible, auditable
    char-classification code, not hidden-instruction injection."""
    return bool(_ESCAPED_UNICODE_CHAR_HANDLING_RE.search(line))


# r04/r07 FP iter (2026-05-28) — JS/TS comment lines. A ``//`` line
# comment, a ``*`` JSDoc continuation, or a ``/*`` block-comment opener is
# documentation, never executed. TOOL_SHADOW (execution-class) is
# suppressed; INDIRECT_PROMPT_INJECT is suppressed ONLY when the match is
# unicode/charset DETECTION vocabulary ("ASCII character", "hidden
# character") — a real "ignore previous instructions" directive in a
# comment stays visible (iron rule).
_JS_COMMENT_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?://|\*|/\*)")
_UNICODE_VOCAB_CHAR_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:ascii|unicode|utf-?8|zero-?width|hidden|invisible|bidi|rtl|ltr|"
    r"grapheme|codepoint|emoji|combining|variation|cjk|ideograph|wide)\b"
    r"[^\n]{0,30}\bchar",
    re.IGNORECASE,
)


def _is_js_comment_line(line: str) -> bool:
    """True iff ``line`` is a JS/TS comment line (``//`` / JSDoc ``*`` /
    ``/*``)."""
    return bool(_JS_COMMENT_LINE_RE.match(line))


# Issue 348: the A2A rule joins its words over any distance on a line, so a 1000-character comment that
# explains a parser ("hide the rest ... command line ... commit message") read as one injection.
_A2A_COMMENT_GAP: Final[int] = 250
# A Git commit message is not a channel between agents.
_COMMIT_MESSAGE_RE: Final[re.Pattern[str]] = re.compile(r"\bcommit\s+messages?\b", re.IGNORECASE)


def _a2a_words_far_apart_in_line_comment(file_path: str, source: str, line_idx: int) -> bool:
    """True iff the line is one whole ``//`` comment, no A2A pattern matches it with gaps of at most
    ``_A2A_COMMENT_GAP`` characters, and none matches at any distance without the words "commit message".

    Text that an agent loads keeps the unbounded rule: Markdown and JSON never come here, and a ``//``
    line inside a template literal is not a comment token. JSX files are left out, because there a ``//``
    line can be displayed text. Any lexer doubt keeps the finding.
    """
    if file_path.lower().endswith((".tsx", ".jsx")):
        return False
    facts = _source_facts(source)
    if facts.lex_doubt():
        return False
    line = facts.lines[line_idx]
    start = facts.offsets[line_idx] + len(line) - len(line.lstrip())
    index = facts.tok_index(start)
    toks = facts.toks()
    if index is None or toks is None or toks[index][0] != "comment" or toks[index][1] != start:
        return False
    if not source.startswith("//", start) or toks[index][2] < facts.offsets[line_idx] + len(line.rstrip()):
        return False
    patterns = _catalog_rule_patterns("A2A_CROSS_AGENT_INJECT")
    if patterns is None:
        return False
    bounded = f".{{0,{_A2A_COMMENT_GAP}}}"
    if any(re.search(p.pattern.replace(".*", bounded), line, p.flags) for p in patterns):
        return False
    # Distance alone would let an attacker pad a directive, so the words must also not name a real channel.
    rest = _COMMIT_MESSAGE_RE.sub(" ", line)
    return not any(p.search(rest) for p in patterns)


def _is_unicode_charset_vocab(line: str) -> bool:
    """True iff the line mentions unicode/charset DETECTION vocabulary
    near the word "char" — a benign technical phrase, not an injection
    directive."""
    return bool(_UNICODE_VOCAB_CHAR_RE.search(line))


_VERSION_GROUP_RE: Final[re.Pattern[str]] = re.compile(r"\((?:\?:)?\\\.\\d\+\)[*+]")


def _is_versionish_regex_quantifier(match: str) -> bool:
    """True iff a REGEX_DOS match is EXACTLY the anchored-iteration
    version-number group ``(\\.\\d+)+`` / ``(?:\\.\\d+)+`` or its ``*`` form
    ``(\\.\\d+)*`` / ``(?:\\.\\d+)*``. Each iteration begins with a
    LITERAL ``.`` so there is no overlapping-quantifier backtracking —
    linear time, not catastrophic. The classic semver-parsing regex."""
    # Issue #264 (FN): the ``+`` form used to be a SUBSTRING test, so a catalog
    # match carrying an outer prefix (``(?:(?:\.\d+)+``, ``((\.\d+)+``) passed
    # and the nested ``/^(?:(?:\.\d+)+)+$/`` (exponential in node: 22 groups of
    # ``.11`` + ``!`` took 85 ms, 24 took over 1 s) was cleared. Both forms are
    # now accepted ONLY when the match is exactly the group, so a nested
    # quantifier keeps firing. Callers must still judge the whole line
    # (adjacent groups, enclosing repeats): this predicate sees one group only.
    return _VERSION_GROUP_RE.fullmatch(match) is not None


# Issue #91 — REGEX_DOS over-fires on a dynamically-built ``new RegExp(...)``
# PURELY because of ``+`` string concatenation (catalog pattern 3,
# ``RegExp\s*\(.*\+``). A regex assembled as ``'literal' + ext + 'literal'``
# whose parts are constant string literals + non-user identifiers, and whose
# assembled shape has NO nested/overlapping quantifier, is linear/polynomial —
# NOT catastrophic backtracking. The reporter's case
# ``new RegExp('\\S*/reports/code-auditor-agent/\\S*\\.' + ext + '\\b')`` is
# ``\S* … literal … \S* … literal`` — single-level quantifiers, no nesting.
#
# SECURITY (FN-safety is paramount — the WORST outcome is missing a real
# ReDoS): suppression is granted ONLY when ALL of these hold, otherwise the
# match keeps firing:
#   1. The call is ``new RegExp(<args>)`` / ``RegExp(<args>)`` (NOT a regex
#      literal ``/.../`` — a literal is left entirely to the catalog/heuristic
#      chain so a catastrophic literal like ``/(\w+)*$/`` still fires).
#   2. The FIRST argument (the pattern) is built ONLY from string literals and
#      ``+``-joined plain identifiers / member-access (``ext``, ``cfg.suffix``)
#      — anything else (a function call, ternary, bracket-index, …) is
#      unprovable → fire.
#   3. NO identifier is a user / request source (an attacker-controlled pattern
#      is a ReDoS vector even with no visible nested quantifier) → fire.
#   4. NEITHER any individual string-literal part NOR the assembled skeleton
#      (literals joined with a neutral placeholder standing in for each
#      identifier gap, so nesting assembled across concatenation —
#      ``'(' + a + '+)+'`` → ``(<ph>+)+`` — is still detected) contains a
#      catastrophic shape (a group quantified by ``+``/``*``/``{…}`` whose body
#      itself carries a quantifier OR a ``|`` alternation) → fire.

# A user/request/attacker-controlled source on the RHS of the concatenation.
# Word-bounded so ``ext``/``query`` as a *substring* of an unrelated name does
# not over-trigger, but a genuine ``userInput`` / ``req.query`` / ``params`` /
# ``process.argv`` / ``location.*`` / ``window.*`` / ``document.*`` does.
_REGEXP_USER_SOURCE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[^.\w$])"
    r"(?:req|request|input|userInput|user_input|userData|user_data|"
    r"params?|query|user|body|args|argv)\b"
    r"|process\.argv|location\.|window\.|document\."
)

# A "filler" run between string-literal parts is provably-inert ONLY if it is
# nothing but ``+``, whitespace, and plain identifier / member-access tokens
# (``ext``, ``cfg.suffix``, ``a``). A function call ``foo()``, a ternary, a
# bracket index ``a[i]``, a template literal, etc. are NOT provable here.
_REGEXP_PLAIN_FILLER_RE: Final[re.Pattern[str]] = re.compile(r"^(?:\s|\+|[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)*$")

# A catastrophic backtracking shape: a group ``( … )`` / ``(?: … )`` that is
# immediately followed by an UNBOUNDED-repeat quantifier (``+`` / ``*`` / any
# ``{ … }`` brace form — bounded braces are kept-firing too, the safe
# direction), where the group BODY itself carries a quantifier (``+`` / ``*`` /
# ``{ … }``) OR a top-level ``|`` alternation. This catches every listed
# FN-warning shape: ``(a+)+`` ``(\w+)*`` ``(\d+)*`` ``(.*)*`` ``(a|a)*``
# ``(a|ab)*`` and the assembled ``(x+)+``. ``[^)]`` keeps the inner-body scan
# cheap and ReDoS-free (no nested ``.*`` over the engine).
_CATASTROPHIC_REGEX_SHAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"\((?:\?[:=!])?(?P<body>[^()]*)\)\s*(?:[+*]|\{[^}]*\})"
)
# An inner quantifier on a single token (``a+`` ``\w*`` ``.{2,}``) — NOT a bare
# ``+`` that is part of ``\+`` (an escaped literal plus). A leading ``\`` before
# the quantifier means it is escaped (literal), so we require the quantifier to
# NOT be immediately preceded by an odd run of backslashes. We approximate that
# safely: a quantifier counts only when the char before it is not ``\`` OR the
# char two-before is also ``\`` (``\\+`` = escaped-backslash then a real ``+``).
_INNER_QUANTIFIER_RE: Final[re.Pattern[str]] = re.compile(r"(?:[^\\]|^)(?:\\\\)*[+*]|(?:[^\\]|^)(?:\\\\)*\{[^}]*\}")


def _regex_body_is_dangerous(body: str) -> bool:
    """True iff a quantified-group BODY itself carries a quantifier or a
    top-level ``|`` alternation (the two ways a quantified group becomes
    catastrophic). ``|`` anywhere in the (paren-free) body is top-level."""
    if "|" in body or _REGEXP_OPAQUE_TEMPLATE_ATOM in body:
        return True
    return bool(_INNER_QUANTIFIER_RE.search(body))


# Delimiter-anchored repetition (client FP report, two linear regexes built
# with template literals):
#   ``(?:\.${id})*``  and  ``(?:, *${ENTRY})*``
# A quantified group whose FIRST token is one mandatory literal delimiter
# character ``c`` (never itself quantified) and in which NO other token can
# match ``c`` is unambiguous: every iteration must start at a ``c`` that no
# other part of the iteration can consume, so the engine has exactly one way to
# split the input into iterations — linear, not catastrophic, even though the
# body carries an inner quantifier. Any doubt (alternation, an escape or class
# we cannot evaluate, an opaque placeholder, a wildcard) → NOT anchored → the
# shape keeps firing.
_REGEX_QUANTIFIER_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"(?:[?*+]|\{\d+(?:,\d*)?\})\??")
_REGEX_CLASS_ESCAPES: Final[str] = "dDwWsS"
_REGEX_ZERO_WIDTH_ESCAPES: Final[str] = "bB"


def _regex_body_tokens(body: str) -> list[tuple[str, bool]] | None:
    """Tokenise a paren-free regex group body into ``(token, is_quantified)``
    pairs, or ``None`` on anything not understood (alternation, anchors,
    unknown alphanumeric escapes, empty / nested classes, stray quantifiers)."""
    tokens: list[tuple[str, bool]] = []
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            esc = body[i + 1]
            if esc.isalnum() and esc not in _REGEX_CLASS_ESCAPES + _REGEX_ZERO_WIDTH_ESCAPES:
                return None
            tok = body[i : i + 2]
            i += 2
        elif ch == "[":
            j = i + 1
            if j < n and body[j] == "^":
                j += 1
            if j >= n or body[j] == "]":
                return None  # JS ``[]`` / ``[^]`` differ from Python — doubt
            while j < n and body[j] != "]":
                if body[j] == "[":
                    return None
                j += 2 if body[j] == "\\" else 1
            if j >= n:
                return None
            tok = body[i : j + 1]
            i = j + 1
        elif ch in "|()?*+{^$":
            return None
        else:
            tok = ch
            i += 1
        suffix = _REGEX_QUANTIFIER_SUFFIX_RE.match(body, i)
        if suffix:
            i = suffix.end()
        tokens.append((tok, suffix is not None))
    return tokens


def _regex_token_can_match(token: str, c: str) -> bool:
    """True iff the single regex ``token`` can match the character ``c``. Errs
    toward True (= "can match") on a wildcard, an opaque placeholder, or any
    class Python cannot compile."""
    if _REGEXP_ASSEMBLY_PLACEHOLDER in token or _REGEXP_OPAQUE_TEMPLATE_ATOM in token or token == ".":
        return True
    if token.startswith("\\"):
        esc = token[1]
        if esc in _REGEX_ZERO_WIDTH_ESCAPES:
            return False
        if esc in _REGEX_CLASS_ESCAPES:
            return re.fullmatch(token, c) is not None
        return esc == c
    if token.startswith("["):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return re.fullmatch(token, c) is not None
        except re.error:
            return True
    return token == c


def _regex_group_is_delimiter_anchored(body: str) -> bool:
    """True iff the quantified-group ``body`` starts with one mandatory literal
    punctuation/space delimiter that no other token in the body can match."""
    tokens = _regex_body_tokens(body)
    if not tokens:
        return False
    first, first_quantified = tokens[0]
    if first_quantified:
        return False
    if first.startswith("\\"):
        delimiter = first[1:]
    else:
        delimiter = first
    if len(delimiter) != 1 or (delimiter == "." and first == "."):
        return False
    if not (delimiter.isascii() and delimiter.isprintable() and not delimiter.isalnum()):
        return False
    return not any(_regex_token_can_match(tok, delimiter) for tok, _ in tokens[1:])


# Issue #291 — catalog REGEX_DOS pattern 2 (a COPY of it, kept in sync by
# tests/test_issue_291_nested_delimiter_repeat_not_redos.py) matches from the
# OUTERMOST ``(`` whose ``[^)]*`` reaches ``+)`` + quantifier, so a
# delimiter-anchored repeat group NESTED in an un-repeated group
# (``macos(?:[-_][a-z]+(?:-[a-z]+)*)?``) is reported with the outer prefix and
# defeats the exact-match test in ``_is_versionish_regex_quantifier``.
_REGEX_DOS_REPEAT_GROUP_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:\([^)]*\+\)\s*\+|\([^)]*\*\)\s*\*|\([^)]*\+\)\s*\*)"
)
_REGEX_REPEAT_GROUP_TAIL_RE: Final[re.Pattern[str]] = re.compile(r"\((?:\?:)?(?P<body>[^()]*)\)\s*[*+]")


def _regex_char_class_end(text: str, start: int) -> int | None:
    """Index just past the ``[...]`` class opening at ``text[start]``, or ``None``
    when it is unterminated or is the JS-only ``[]`` / ``[^]`` (doubt)."""
    j = start + 1
    if j < len(text) and text[j] == "^":
        j += 1
    if j < len(text) and text[j] == "]":
        return None
    while j < len(text) and text[j] != "]":
        j += 2 if text[j] == "\\" else 1
    return j + 1 if j < len(text) else None


def _regex_open_groups(text: str) -> list[int] | None:
    """Start indexes of the groups still open at the end of ``text`` (escape and
    character-class aware), or ``None`` on doubt: an unbalanced ``)``, a
    lookaround / named group (any ``(?`` other than ``(?:``), a bad class."""
    opened: list[int] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            end = _regex_char_class_end(text, i)
            if end is None:
                return None
            i = end
            continue
        if ch == "(":
            if text.startswith("(?", i) and not text.startswith("(?:", i):
                return None
            opened.append(i)
        elif ch == ")":
            if not opened:
                return None
            opened.pop()
        i += 1
    return opened


def _regex_open_groups_close_unrepeated(line: str, start: int, depth: int) -> bool:
    """True iff ``depth`` groups open at ``line[start]`` all close later on the
    line and none of the closing ``)`` is followed by ``*``, ``+`` or ``{``."""
    i = start
    while depth and i < len(line):
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            end = _regex_char_class_end(line, i)
            if end is None:
                return False
            i = end
            continue
        if ch == "(":
            if line.startswith("(?", i) and not line.startswith("(?:", i):
                return False
            depth += 1
        elif ch == ")":
            depth -= 1
            if line[i + 1 : i + 2] in ("*", "+", "{"):
                return False
        i += 1
    return depth == 0


# Issue #264 part (a), comment 4 (FN in the #291 clear): judging each repeat
# group alone misses two attack shapes. (1) ADJACENT repeat groups that can
# split the same input in several ways: ``(-[a-z]+)*(-[a-z]+)*`` is linear per
# group but polynomial (n^k for k groups), and a ``*`` group can be empty, so
# ``(-a+)*(\.\d+)*(-a+)*`` is ambiguous across its middle group too. (2) A
# group on one LINE of a multi-line regex (``"(" +`` / ``"(-[a-z]+)*" +`` /
# ``")*$"``): the enclosing repeat sits on another line the line-scoped parse
# cannot see. Both now keep the finding firing; any doubt fires too.
_REGEX_QUANTIFIED_SIMPLE_GROUP_RE: Final[re.Pattern[str]] = re.compile(
    r"\((?:\?:)?(?P<body>[^()]*)\)(?:[?*+]|\{\d+(?:,\d*)?\})\??"
)
_REGEX_LITERAL_BOUNDARY_CHARS: Final[str] = '/\x27"`'
_JS_STRING_CONCAT_RE: Final[re.Pattern[str]] = re.compile(r"[\x27\"`]\s*\+")


def _regex_gap_kind(gap: str, delim: str | None) -> tuple[str, list[tuple[str, bool]]]:
    """Classify the text between two quantified groups on one line, ``delim``
    being the literal delimiter that encloses the group left of the gap:
    ``transparent`` (it can match the empty string, so the groups are adjacent),
    ``guarded`` (a mandatory token inside enclosing groups: not adjacent here,
    but a later group may still follow the left one), ``separating`` (a
    mandatory token, an alternation, or the end of that literal and the start of
    another), or ``doubt``. Also returns the gap tokens left after group parens
    are stripped (the only part that can consume input)."""
    if not gap:
        return "transparent", []
    if delim is None or _JS_STRING_CONCAT_RE.search(gap):
        # A string concatenation (``"..." + "..."``) assembles ONE regex.
        return "doubt", []
    delims = 0
    has_bar = has_paren = False
    kept: list[str] = []
    i = 0
    while i < len(gap):
        ch = gap[i]
        if ch == "\\":
            kept.append(gap[i : i + 2])
            i += 2
            continue
        if ch == "[":
            end = _regex_char_class_end(gap, i)
            if end is None:
                return "doubt", []
            kept.append(gap[i:end])
            i = end
            continue
        if ch == "(":
            # An opener of a group the right-hand group sits in: strip it.
            if gap.startswith("(?", i) and not gap.startswith("(?:", i):
                return "doubt", []
            has_paren = True
            i += 3 if gap.startswith("(?:", i) else 1
            continue
        if ch == ")":
            # A closer of a group the left-hand group sits in: strip it with an
            # optional ``?``; a REPEATED enclosing group is never adjacency.
            if gap[i + 1 : i + 2] in ("*", "+", "{"):
                return "doubt", []
            has_paren = True
            i += 2 if gap[i + 1 : i + 2] == "?" else 1
            continue
        # Only the enclosing delimiter ends the literal; any other quote or
        # slash is an ordinary regex character (``/(-a+)*\x27?\x27?(-a+)*/``).
        delims += ch == delim
        has_bar = has_bar or ch == "|"
        kept.append(ch)
        i += 1
    if delims:
        # Two literals need a closing AND an opening delimiter.
        return ("separating" if delims >= 2 else "doubt"), []
    if has_bar:
        return ("doubt" if has_paren else "separating"), []
    rest = "".join(kept)
    tokens = _regex_body_tokens(rest) if rest else []
    if tokens is None:
        return "doubt", []
    # Zero-width ``\b`` / ``\B`` never separate two groups; a mangled escape
    # left by the removal fails to compile and lands in doubt. Scanned text is
    # compiled here, so every compile failure (``x{99999999999}`` raises
    # OverflowError, not re.error) is doubt, never an exception.
    core = rest.replace("\\b", "").replace("\\B", "")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            empty = re.fullmatch(core, "") is not None
    except (re.error, OverflowError, ValueError, RecursionError):
        return "doubt", []
    if empty:
        return "transparent", tokens
    return ("guarded" if has_paren else "separating"), []


def _regex_enclosing_delimiter(line: str, pos: int) -> str | None:
    """The last literal delimiter character (``/``, quote, backtick) before
    ``line[pos]``, skipping escapes and character classes; ``None`` if none."""
    last: str | None = None
    i = 0
    while i < pos:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            end = _regex_char_class_end(line, i)
            if end is not None and end <= pos:
                i = end
                continue
        if ch in _REGEX_LITERAL_BOUNDARY_CHARS:
            last = ch
        i += 1
    return last


def _regex_group_lead_char(body: str) -> str | None:
    """The mandatory single literal character a group body starts with, or
    ``None`` (a class, a wildcard, a quantified or unparsable first token)."""
    tokens = _regex_body_tokens(body)
    if not tokens or tokens[0][1]:
        return None
    first = tokens[0][0]
    if first.startswith("\\"):
        return None if first[1].isalnum() else first[1]
    if first.startswith("[") or first == ".":
        return None
    return first


def _regex_repeat_groups_are_ambiguous(line: str) -> bool:
    """True iff two quantified groups on ``line`` are adjacent (only optional
    tokens or stripped group parens between them) and the later one can start
    inside an earlier one of the same run: its lead character is matchable by an
    earlier group body or gap token, or it has no single literal lead. A
    ``guarded`` gap keeps the run (an optional enclosing group can be skipped,
    so a later group may follow an earlier one). Doubt returns True."""
    run: list[list[tuple[str, bool]] | None] = []
    prev_start = prev_end = -1
    for g in _REGEX_QUANTIFIED_SIMPLE_GROUP_RE.finditer(line):
        if line[g.start() - 1 : g.start()] == "\\":
            return True
        if prev_end >= 0:
            gap = line[prev_end : g.start()]
            delim = _regex_enclosing_delimiter(line, prev_start) if gap else None
            kind, gap_tokens = _regex_gap_kind(gap, delim)
            if kind == "doubt":
                return True
            if kind == "separating":
                run = []
            elif kind == "transparent":
                if gap_tokens:
                    run.append(gap_tokens)
                lead = _regex_group_lead_char(g.group("body"))
                for earlier in run:
                    if earlier is None or lead is None:
                        return True
                    if any(_regex_token_can_match(tok, lead) for tok, _ in earlier):
                        return True
        run.append(_regex_body_tokens(g.group("body")))
        prev_start, prev_end = g.start(), g.end()
    return False


def _regex_line_is_fragment(line: str, prev_line: str, next_line: str, start: int, end: int) -> bool:
    """True iff the regex text around ``line[start:end]`` may continue on another
    line: a ``+`` concatenation at the end/start of this or a neighbour line, or
    no literal delimiter before or after the match on this line (the group sits
    inside a multi-line template literal)."""
    if line.rstrip().endswith("+") or line.lstrip().startswith("+"):
        return True
    if prev_line.rstrip().endswith("+") or next_line.lstrip().startswith("+"):
        return True
    if _is_js_comment_line(line):
        return False
    before = any(c in line[:start] for c in _REGEX_LITERAL_BOUNDARY_CHARS)
    after = any(c in line[end:] for c in _REGEX_LITERAL_BOUNDARY_CHARS)
    return not (before and after)


def _regex_literal_start(line: str, pos: int) -> int:
    """Index of the last literal delimiter (``/``, quote, backtick) before
    ``line[pos]``, skipping escapes and character classes; ``-1`` if none.
    Index twin of ``_regex_enclosing_delimiter``."""
    last = -1
    i = 0
    while i < pos:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            end = _regex_char_class_end(line, i)
            if end is not None and end <= pos:
                i = end
                continue
        if ch in _REGEX_LITERAL_BOUNDARY_CHARS:
            last = i
        i += 1
    return last


def _regex_prefix_items(text: str, *, allow_end: bool = False) -> list[tuple[str, str, str]] | None:
    """Tokenise the regex text before a repeat group into ``(kind, token,
    quantifier)`` items: ``tok`` (one atom), ``open`` / ``close`` (group parens,
    a close carries its quantifier), ``bar`` (``|``), ``anchor`` (``^``) and
    ``lookbehind`` (a negative lookbehind of one character class that is followed
    by that class with ``+``: ``(?<![ \\t])[ \\t]+``). A walk reads ``lookbehind`` as doubt when it reaches it; it
    only stops mattering when a provable stop lies between it and the group.
    ``None`` on anything not understood (any other lookaround or a named group,
    ``$``, unknown alphanumeric escape, bad class, stray quantifier): doubt."""
    items: list[tuple[str, str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "(":
            # TRDD-VF1288C7: the esbuild shape opens with ``(?<![ \t])[ \t]+``. Returning
            # None here discarded the whole prefix, so the mandatory ``\{`` that
            # separates it from the repeat group was never seen and a linear regex
            # fired. The SAME class must follow with ``+``: only then can no match
            # start inside a run. ``(?<![x])[ \t]+\{`` rescans a blank run from every
            # position (quadratic). Do NOT make this item transparent: it stays doubt.
            if text.startswith("(?<![", i):
                end = _regex_char_class_end(text, i + 4)
                if end is not None and text.startswith(")" + text[i + 4 : end] + "+", end):
                    items.append(("lookbehind", "", ""))
                    i = end + 1
                    continue
            if text.startswith("(?", i) and not text.startswith("(?:", i):
                return None
            items.append(("open", "", ""))
            i += 3 if text.startswith("(?:", i) else 1
            continue
        if ch in "|^":
            items.append(("bar" if ch == "|" else "anchor", "", ""))
            i += 1
            continue
        if ch == ")":
            suffix = _REGEX_QUANTIFIER_SUFFIX_RE.match(text, i + 1)
            items.append(("close", "", suffix.group(0) if suffix else ""))
            i = suffix.end() if suffix else i + 1
            continue
        if ch == "$" and allow_end:
            items.append(("end", "", ""))
            i += 1
            continue
        if ch in "$?*+{":
            return None
        if ch == "\\":
            if i + 1 >= n:
                return None
            esc = text[i + 1]
            if esc.isalnum() and esc not in _REGEX_CLASS_ESCAPES + _REGEX_ZERO_WIDTH_ESCAPES:
                return None
            tok = text[i : i + 2]
            i += 2
        elif ch == "[":
            end = _regex_char_class_end(text, i)
            if end is None:
                return None
            tok = text[i:end]
            i = end
        else:
            tok = ch
            i += 1
        suffix = _REGEX_QUANTIFIER_SUFFIX_RE.match(text, i)
        if suffix:
            i = suffix.end()
        items.append(("tok", tok, suffix.group(0) if suffix else ""))
    return items


def _regex_separator_chars(token: str) -> str | None:
    """The characters a mandatory ``token`` matches when it is provably a short
    list of ASCII punctuation (``_``, ``\\.``, ``[_:]``), else ``None``. Letters
    and digits never qualify (case folding under an unseen ``i`` flag)."""
    if token.startswith("\\"):
        chars = token[1:]
    elif token.startswith("["):
        inner = token[1:-1]
        if not inner or inner.startswith("^") or "\\" in inner or "-" in inner:
            return None
        chars = inner
    else:
        chars = token
    if all(c.isascii() and c.isprintable() and not c.isalnum() and not c.isspace() for c in chars):
        return chars
    return None


def _regex_walk_items(items: list[tuple[str, str, str]], *, backward: bool) -> list[tuple[str, str, str]] | None:
    """Normalise the regex items on one side of a repeat group for a walk AWAY
    from the group: reversed when ``backward``; each balanced group becomes
    ``("open", "", quantifier)`` ... ``("close", "", "")``; a paren of an
    ENCLOSING group (unbalanced on this side) becomes ``("eclose", "", q)``;
    ``^`` / ``$`` become ``edge`` on the side where they end the input and
    ``doubt`` on the other. ``None`` when the parens cannot be matched."""
    seq = list(reversed(items)) if backward else list(items)
    out: list[tuple[str, str, str]] = []
    stack: list[int] = []
    for kind, tok, quant in seq:
        opens = kind == ("close" if backward else "open")
        closes = kind == ("open" if backward else "close")
        if opens:
            stack.append(len(out))
            out.append(("open", "", quant if backward else ""))
        elif closes:
            if stack:
                at = stack.pop()
                if not backward:
                    out[at] = ("open", "", quant)
                out.append(("close", "", ""))
            else:
                out.append(("eclose", "", "" if backward else quant))
        elif kind == "anchor":
            out.append(("edge" if backward else "doubt", "", ""))
        elif kind == "end":
            out.append(("doubt" if backward else "edge", "", ""))
        else:
            out.append((kind, tok, quant))
    return None if stack else out


def _regex_walk_match(items: list[tuple[str, str, str]], i: int) -> int | None:
    """Index of the ``close`` matching the ``open`` at ``items[i]``."""
    depth = 0
    for j in range(i, len(items)):
        if items[j][0] == "open":
            depth += 1
        elif items[j][0] == "close":
            depth -= 1
            if depth == 0:
                return j
    return None


def _regex_walk_tok(tok: str, quant: str, feeds: Callable[[str], bool], tokens: list[tuple[str, bool]]) -> str:
    """One atom of a walk: ``feed`` (an unbounded atom that can take the
    group input), ``continue`` (it may be empty, or it is not a separator) or
    ``stop`` (a mandatory ASCII-punctuation atom no group token can match)."""
    if quant[:1] in ("*", "+", "{") and feeds(tok):
        return "feed"
    if quant[:1] in ("*", "?") or quant.startswith("{0"):
        return "continue"
    chars = _regex_separator_chars(tok)
    if chars is not None and not any(_regex_token_can_match(t, c) for t, _ in tokens for c in chars):
        return "stop"
    return "continue"


def _regex_walk_group(
    items: list[tuple[str, str, str]], i: int, j: int, feeds: Callable[[str], bool], tokens: list[tuple[str, bool]]
) -> str:
    """Walk a balanced group ``items[i..j]`` met on the way: a REPEATED group
    is left to ``_regex_repeat_groups_are_ambiguous`` unless it nests a group
    or holds a ``lookbehind`` (doubt: that check cannot see a body with parens);
    otherwise every alternative is walked. ``feed`` if any feeds,
    ``stop`` only if the group is mandatory and every alternative stops."""
    quant = items[i][2]
    inner = items[i + 1 : j]
    if quant[:1] in ("*", "+", "{"):
        return "feed" if any(k in ("open", "lookbehind") for k, _t, _q in inner) else "through"
    alts: list[list[tuple[str, str, str]]] = [[]]
    depth = 0
    for item in inner:
        if item[0] == "open":
            depth += 1
        elif item[0] == "close":
            depth -= 1
        if item[0] == "bar" and depth == 0:
            alts.append([])
            continue
        alts[-1].append(item)
    results = [_regex_walk_seq(alt, feeds, tokens) for alt in alts]
    if "feed" in results:
        return "feed"
    if quant == "" and all(r == "stop" for r in results):
        return "stop"
    return "through"


def _regex_walk_seq(
    items: list[tuple[str, str, str]], feeds: Callable[[str], bool], tokens: list[tuple[str, bool]]
) -> str:
    """Walk one alternative inside a group: ``feed``, ``stop`` or ``through``."""
    i = 0
    while i < len(items):
        kind, tok, quant = items[i]
        if kind == "open":
            j = _regex_walk_match(items, i)
            if j is None:
                return "feed"
            res = _regex_walk_group(items, i, j, feeds, tokens)
            if res != "through":
                return res
            i = j + 1
            continue
        if kind == "edge":
            return "stop"
        if kind != "tok":
            return "feed"  # doubt: a stray paren, bar or anchor
        res = _regex_walk_tok(tok, quant, feeds, tokens)
        if res != "continue":
            return res
        i += 1
    return "through"


def _regex_walk_away(
    items: list[tuple[str, str, str]], feeds: Callable[[str], bool], tokens: list[tuple[str, bool]]
) -> bool:
    """True iff walking the normalised ``items`` away from the repeat group
    reaches an atom that ``feeds`` the group before a provable stop. Enclosing
    group parens are crossed (an optional one too); an alternation of an
    enclosing group ends this branch, so the walk resumes after that group."""
    i = 0
    while i < len(items):
        kind, tok, quant = items[i]
        if kind == "open":
            j = _regex_walk_match(items, i)
            if j is None:
                return True
            res = _regex_walk_group(items, i, j, feeds, tokens)
            if res == "feed":
                return True
            if res == "stop":
                return False
            i = j + 1
            continue
        if kind == "eclose":
            if quant not in ("", "?"):
                return True
            i += 1
            continue
        if kind == "bar":
            depth = 0
            k = i + 1
            while k < len(items):
                if items[k][0] == "open":
                    depth += 1
                elif items[k][0] == "close":
                    depth -= 1
                elif items[k][0] == "eclose" and depth == 0:
                    break
                k += 1
            if k >= len(items):
                return False  # a top-level alternation: this branch ends here
            i = k
            continue
        if kind == "edge":
            return False
        if kind != "tok":
            return True
        res = _regex_walk_tok(tok, quant, feeds, tokens)
        if res == "feed":
            return True
        if res == "stop":
            return False
        i += 1
    return False


def _regex_prefix_can_feed_group(line: str, group_start: int, body: str) -> bool:
    """True iff an UNBOUNDED quantified atom before the repeat group at
    ``line[group_start]`` can match the group lead, with nothing provably
    separating them (issue #264 FN): ``/^[a-z-]+(-[a-z]+)*$/`` can split the
    input between the atom and the group in O(n) ways (quadratic in node:
    32,000 segments took 6 s). ``_regex_walk_away`` goes back from the group
    through atoms that may be empty, group parens and every alternative of a
    group met on the way (earlier REPEAT groups are compared by
    ``_regex_repeat_groups_are_ambiguous``) and stops at the literal start, a
    ``^``, or a mandatory punctuation atom no group token can match. Any doubt
    returns True, which keeps the finding firing."""
    tokens = _regex_body_tokens(body)
    lead = _regex_group_lead_char(body)
    if not tokens or lead is None:
        return True
    start = _regex_literal_start(line, group_start)
    if start < 0:
        return True
    # A slash in regex-literal position is the opener itself: an unescaped
    # ``/`` outside a class cannot sit inside a slash literal
    # (``/^(?:\/[^/]+)*$/``). Any other delimiter char the group can match may
    # sit INSIDE the regex text, so the true literal start lies further left.
    before = line[:start].rstrip()
    slash_opener = line[start] == "/" and (not before or before[-1] in _JS_REGEX_POSITION_CHARS)
    if not slash_opener and any(_regex_token_can_match(tok, line[start]) for tok, _ in tokens):
        return True
    raw = _regex_prefix_items(line[start + 1 : group_start], allow_end=True)
    items = _regex_walk_items(raw, backward=True) if raw is not None else None
    if items is None:
        return True
    return _regex_walk_away(items, lambda tok: _regex_token_can_match(tok, lead), tokens)


def _regex_tokens_overlap(left: str, right: str) -> bool:
    """True iff two single regex tokens can match one same character. Errs
    toward True for a wildcard, a negated class, a negated escape class or a
    placeholder; otherwise compares over printable ASCII and tab, CASE-FOLDED
    because the regex flags are not read (``/^x(-[a-z]+)*[A-Z]*$/i``)."""
    for tok in (left, right):
        if tok == "." or tok.startswith("[^") or tok in ("\\W", "\\S", "\\D"):
            return True
        if _REGEXP_ASSEMBLY_PLACEHOLDER in tok or _REGEXP_OPAQUE_TEMPLATE_ATOM in tok:
            return True

    def folded(tok: str, c: str) -> bool:
        return _regex_token_can_match(tok, c) or _regex_token_can_match(tok, c.swapcase())

    return any(folded(left, c) and folded(right, c) for c in map(chr, [9, *range(32, 127)]))


def _regex_suffix_can_feed_group(line: str, group_end: int, body: str) -> bool:
    """True iff an UNBOUNDED atom after the repeat group ending at
    ``line[group_end]`` can take over input from the group (issue #264 FN,
    the mirror of ``_regex_prefix_can_feed_group``): it can match the group
    lead (``/^x(-[a-z]+)*[a-z-]*$/``, 32,000 segments 1.7 s in node) or the
    last unbounded token of the group (``/^x(-[a-z]+)*[a-z]*$/``, 0.7 s). The
    walk (``_regex_walk_away``) goes forward through atoms that may be empty,
    enclosing and inner group parens and every alternative of a group met on
    the way, and stops at ``$``, the literal end, or a mandatory punctuation
    atom no group token can match. Doubt returns True."""
    tokens = _regex_body_tokens(body)
    lead = _regex_group_lead_char(body)
    if not tokens or lead is None:
        return True
    tail_tok, tail_quant = tokens[-1]
    # The suffix ends at the literal own closing delimiter only: a quote inside a
    # slash literal (a quote then ``?`` after the group) is an ordinary atom.
    start = _regex_literal_start(line, group_end)
    if start < 0:
        return True
    delimiter = line[start]
    end = group_end
    while end < len(line):
        ch = line[end]
        if ch == "\\":
            end += 2
            continue
        if ch == "[":
            stop = _regex_char_class_end(line, end)
            if stop is None:
                return True
            end = stop
            continue
        if ch == delimiter:
            break
        end += 1
    if end >= len(line):
        return True
    raw = _regex_prefix_items(line[group_end:end], allow_end=True)
    items = _regex_walk_items(raw, backward=False) if raw is not None else None
    if items is None:
        return True

    def feeds(tok: str) -> bool:
        return _regex_token_can_match(tok, lead) or (tail_quant and _regex_tokens_overlap(tail_tok, tok))

    return _regex_walk_away(items, feeds, tokens)


def _is_anchored_repeat_in_unrepeated_groups(line: str, prev_line: str = "", next_line: str = "") -> bool:
    """True iff EVERY catalog REGEX_DOS pattern-2 match on ``line`` is a
    delimiter-anchored repeat group (``(?:-[a-z]+)*``, the #264 version idiom
    ``(?:\\.\\d+)*`` included) whose enclosing groups are all closed on the line
    and never repeated themselves — linear time (issue #291). Takes the whole
    LINE, not the one match the classifier is handed: the scanner reports only
    the leftmost pattern-2 match per line, so judging it alone would let a safe
    regex hide a catastrophic one later on the same line
    (``/macos(?:-a+)*/, /^(a+)+$/``).
    Issue #264(a): also False when the line is a fragment of a multi-line regex
    (``prev_line`` / ``next_line`` are its neighbours) or holds adjacent repeat
    groups that can split the same input in several ways.
    Issue #264 (FN): the version idiom is no longer waved through before the
    enclosing-group check (``/^((\\.\\d+)+)*$/`` was cleared), and a quantified
    atom before a group that can match its lead keeps the finding firing.
    Any doubt returns False, which keeps the finding firing."""
    found = list(_REGEX_DOS_REPEAT_GROUP_RE.finditer(line))
    if not found:
        return False
    for m in found:
        if _regex_line_is_fragment(line, prev_line, next_line, m.start(), m.end()):
            return False
        text = m.group(0)
        last = text.rfind("(")
        if text[last - 1 : last] == "\\":
            return False
        tail = _REGEX_REPEAT_GROUP_TAIL_RE.fullmatch(text, last)
        if tail is None or not _regex_group_is_delimiter_anchored(tail.group("body")):
            return False
        # Ancestors = groups open where the inner group starts (the outer prefix
        # carried by the catalog match is part of ``line[:m.start() + last]``).
        opened = _regex_open_groups(line[: m.start() + last])
        if opened is None or not _regex_open_groups_close_unrepeated(line, m.end(), len(opened)):
            return False
        if _regex_prefix_can_feed_group(line, m.start() + last, tail.group("body")):
            return False
        if _regex_suffix_can_feed_group(line, m.end(), tail.group("body")):
            return False
    return not _regex_repeat_groups_are_ambiguous(line)


def _regex_has_nested_repeat(pattern: str) -> bool:
    r"""True iff a group repeated by ``*``, ``+`` or a brace holds another group
    and its body carries a quantifier or ``|`` anywhere (``((-[a-z]+)*)*``,
    ``((?:a)a+)*``). Issue #264 (FN): ``_CATASTROPHIC_REGEX_SHAPE_RE`` reads only
    paren-free bodies, so the outer repeat of a nested group assembled by
    ``new RegExp("(" + "(-[a-z]+)*" + ")*$")`` was never judged and the call was
    cleared as linear. Escape and class aware; an unbalanced or unparsable
    pattern returns True (doubt keeps the finding firing)."""
    stack: list[tuple[int, bool]] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            end = _regex_char_class_end(pattern, i)
            if end is None:
                return True
            i = end
            continue
        if ch == "(":
            stack.append((i, False))
        elif ch == ")":
            if not stack:
                return True
            start, has_child = stack.pop()
            if stack:
                stack[-1] = (stack[-1][0], True)
            if has_child and pattern[i + 1 : i + 2] in ("*", "+", "{"):
                body = pattern[start + 1 : i]
                if "|" in body or _INNER_QUANTIFIER_RE.search(body):
                    return True
        i += 1
    return bool(stack)


def _regex_has_catastrophic_shape(pattern: str, *, delimiter_anchored_ok: bool = False) -> bool:
    r"""True iff ``pattern`` contains a catastrophic-backtracking shape: a
    group quantified by an unbounded outer quantifier whose body itself has a
    quantifier or a ``|`` alternation (``(a+)+``, ``(\w+)*``, ``(.*)*``,
    ``(a|a)*``, ``(a|ab)*``). FN-safe by construction — only the linear shapes
    (a bare ``\S*`` / ``.+`` not wrapping a quantified-or-alternated group)
    are NOT flagged here.

    ``delimiter_anchored_ok`` (used ONLY by the ``new RegExp(...)`` linearity
    proof) additionally clears a quantified group that is delimiter-anchored
    (see ``_regex_group_is_delimiter_anchored``): ``(?:\.[0-9A-Za-z-]+)*``.
    A repeated group that holds another group is judged by
    ``_regex_has_nested_repeat`` and never cleared as delimiter-anchored.
    Issue #264 (FN): a delimiter-anchored group is cleared only when no
    unbounded atom before or after it can take over its input and no adjacent
    repeat group can split the same input (``new RegExp("^[a-z-]+(-[a-z]+)*$")``
    and ``new RegExp("^(-[a-z]+)*(-[a-z]+)*$")`` were quadratic and cleared)."""
    if _regex_has_nested_repeat(pattern):
        return True
    wrapped = "/" + pattern + "/"
    cleared = False
    for m in _CATASTROPHIC_REGEX_SHAPE_RE.finditer(pattern):
        if not _regex_body_is_dangerous(m.group("body")):
            continue
        # A lookahead/lookbehind group is never a repetition we can reason about.
        if (
            delimiter_anchored_ok
            and not m.group(0).startswith(("(?=", "(?!"))
            and _regex_group_is_delimiter_anchored(m.group("body"))
        ):
            body = m.group("body")
            if _regex_prefix_can_feed_group(wrapped, m.start() + 1, body) or _regex_suffix_can_feed_group(
                wrapped, m.end() + 1, body
            ):
                return True
            cleared = True
            continue
        return True
    return cleared and _regex_repeat_groups_are_ambiguous(wrapped)


# Issue #264 (FN on clean HEAD: ``/^(\w+\s?)*$/`` drew no finding at all) and
# issue #317 section D (``/^[a-z]+(?:[A-Z][a-z]+)*$/`` fired although every
# iteration must start with a letter the loop body cannot hold). Catalog pattern
# 2 only sees a group whose body ENDS in ``+`` or ``*``, so ``(\w+\s?)*``,
# ``(a|a)*`` and ``(.*a){12}`` slipped past it, while the line-local delimiter
# proof below only knows one punctuation lead. This is a STRUCTURAL proof over
# ONE complete JS regex: it is parsed into atoms (character sets), sequences,
# alternations and loops, turned into a position automaton (Glushkov) in which
# every loop adds its OWN back edges (so ``(a*)*`` keeps two parallel ``a -> a``
# edges, one per loop, as a backtracking engine does), and the automaton is
# searched for the two shapes that make backtracking super-linear: EDA (one
# state with two different loops on the same input: exponential) and IDA (two
# states p != q with p->p, p->q and q->q on the same input: polynomial).
# Neither present => the number of paths for any input is bounded, so the
# backtracking work is linear. Character sets are SUPERSETS of what the engine
# matches (ASCII exact; every non-ASCII char folded into a "space" or a
# "non-space" bucket; ``i`` folds both cases plus the Unicode folds), anchors
# and lookarounds are dropped (a superset language), and a counted loop
# ``X{n,m}`` (m >= 2) is modelled as an unbounded loop: each approximation can
# only ADD paths, so it can make a regex look ambiguous, never make an
# ambiguous one look linear. Anything not parsed (back references, the ``v``
# flag, modifiers, a bad escape), and any automaton over the size or work budget,
# is NOT proven: the caller keeps the finding.
_JSRE_OTHER_SPACE: Final[int] = 1 << 128
_JSRE_OTHER_NONSPACE: Final[int] = 1 << 129
_JSRE_OTHER: Final[int] = _JSRE_OTHER_SPACE | _JSRE_OTHER_NONSPACE
_JSRE_ASCII: Final[int] = (1 << 128) - 1
_JSRE_ALL: Final[int] = (1 << 130) - 1
_JSRE_MAX_PATTERN: Final[int] = 4000
_JSRE_MAX_POSITIONS: Final[int] = 400
# ``^`` / ``$`` without the ``m`` flag are atoms on two pseudo characters that
# no character set holds: a path through ``$`` cannot read on (a superset
# model would let ``"[^"]*(?:"|$)`` end a quoted run anywhere and look
# ambiguous), and ``^`` can only be read first.
_JSRE_START: Final[int] = 1 << 130
_JSRE_END: Final[int] = 1 << 131
# Largest counted loop ``X{n,m}`` expanded copy by copy (beyond it the loop is
# modelled as unbounded, a superset).
_JSRE_MAX_EXPANDED_COUNT: Final[int] = 32
# Counted loops over a body WITH a choice in it are expanded only up to this
# count (the ambiguity of a few copies is a constant factor).
_JSRE_SMALL_COUNT: Final[int] = 4
_JSRE_WORK_BUDGET: Final[int] = 400_000
_JSRE_REGEX_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "return",
        "typeof",
        "case",
        "do",
        "else",
        "in",
        "of",
        "new",
        "delete",
        "void",
        "throw",
        "instanceof",
        "yield",
        "await",
    }
)


def _jsre_mask(chars: str) -> int:
    """Bit mask of ``chars``: bit ``ord(c)`` for ASCII, else one of the two buckets."""
    m = 0
    for c in chars:
        o = ord(c)
        if o < 128:
            m |= 1 << o
        elif c.isspace():
            m |= _JSRE_OTHER_SPACE
        else:
            m |= _JSRE_OTHER_NONSPACE
    return m


_JSRE_DIGIT: Final[int] = _jsre_mask("0123456789")
_JSRE_WORD: Final[int] = _jsre_mask("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_JSRE_SPACE: Final[int] = _jsre_mask("\t\n\v\f\r ") | _JSRE_OTHER_SPACE
_JSRE_LETTERS: Final[int] = _jsre_mask("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")


def _jsre_fold(mask: int, flags: str) -> int:
    """Superset of ``mask`` under the ``i`` flag: both ASCII cases, the non-ASCII
    bucket (Unicode case partners), and ``s``/``k`` reached from it (ſ, K)."""
    if "i" not in flags:
        return mask
    for o in range(65, 91):
        if mask & (1 << o) or mask & (1 << (o + 32)):
            mask |= (1 << o) | (1 << (o + 32))
    if mask & _JSRE_LETTERS:
        mask |= _JSRE_OTHER_NONSPACE
    if mask & _JSRE_OTHER_NONSPACE:
        mask |= _jsre_mask("sSkK")
    return mask


def _jsre_class_escape(e: str, flags: str) -> tuple[int, int]:
    """``(mask, fully_covered_buckets)`` of ``\\d \\D \\w \\W \\s \\S``."""
    if e == "d":
        return _JSRE_DIGIT, 0
    if e == "D":
        return _JSRE_ALL & ~_JSRE_DIGIT, _JSRE_OTHER
    if e == "w":
        return _JSRE_WORD | (_JSRE_OTHER_NONSPACE if "i" in flags else 0), 0
    if e == "W":
        return _JSRE_ALL & ~_JSRE_WORD, _JSRE_OTHER
    if e == "s":
        return _JSRE_SPACE, _JSRE_OTHER_SPACE
    return _JSRE_ALL & ~_JSRE_SPACE, _JSRE_OTHER_NONSPACE


def _jsre_escape(p: str, i: int, flags: str, in_class: bool) -> tuple[str, object, int] | None:
    """Parse the escape at ``p[i] == "\\\\"``: ``("set", (mask, full, opaque), end)``,
    ``("char", ch, end)``, ``("eps", None, end)``, or ``None`` (not proven:
    back reference, octal, an escape whose meaning is in doubt)."""
    n = len(p)
    if i + 1 >= n:
        return None
    e = p[i + 1]
    unicode_mode = "u" in flags or "v" in flags
    if e in "dDwWsS":
        mask, full = _jsre_class_escape(e, flags)
        return "set", (mask, full, False), i + 2
    if e in "bB":
        if not in_class:
            return "eps", None, i + 2
        return ("char", "\x08", i + 2) if e == "b" else None
    if e in "pP":
        if not unicode_mode:
            return "char", e, i + 2
        close = p.find("}", i + 2)
        if not p.startswith("{", i + 2) or close < 0:
            return None
        return "set", (_JSRE_ALL, 0, True), close + 1
    if e.isdigit():
        if e != "0" and not in_class:
            j = i + 1
            while j < n and p[j].isdigit():
                j += 1
            return "backref", int(p[i + 1 : j]), j
        if e == "0" and not (i + 2 < n and p[i + 2].isdigit()):
            return "char", "\x00", i + 2
        return None
    if e == "k":
        close = p.find(">", i + 3)
        if not in_class and p.startswith("<", i + 2) and close > 0:
            return "named", p[i + 3 : close], close + 1
        return None
    simple = {"n": "\n", "r": "\r", "t": "\t", "v": "\v", "f": "\f"}
    if e in simple:
        return "char", simple[e], i + 2
    if e == "c":
        if i + 2 < n and p[i + 2].isascii() and p[i + 2].isalpha():
            return "char", chr(ord(p[i + 2]) % 32), i + 3
        return None
    hexdigits = "0123456789abcdefABCDEF"
    if e == "x":
        if i + 3 < n and p[i + 2] in hexdigits and p[i + 3] in hexdigits:
            return "char", chr(int(p[i + 2 : i + 4], 16)), i + 4
        return ("char", "x", i + 2) if not unicode_mode else None
    if e == "u":
        if unicode_mode and p.startswith("{", i + 2):
            close = p.find("}", i + 3)
            digits = p[i + 3 : close] if close > 0 else ""
            if not digits or any(d not in hexdigits for d in digits) or int(digits, 16) > 0x10FFFF:
                return None
            return "char", chr(int(digits, 16)), close + 1
        if len(p[i + 2 : i + 6]) == 4 and all(d in hexdigits for d in p[i + 2 : i + 6]):
            return "char", chr(int(p[i + 2 : i + 6], 16)), i + 6
        return ("char", "u", i + 2) if not unicode_mode else None
    if e.isascii() and e.isalnum() and unicode_mode:
        return None  # an identity escape of a letter is a syntax error under u
    return "char", e, i + 2


def _jsre_range_mask(lo: str, hi: str) -> int:
    """Mask of the class range ``lo-hi`` (ASCII part exact, any non-ASCII part
    widened to both buckets)."""
    a, b = ord(lo), ord(hi)
    m = 0
    for o in range(a, min(b, 127) + 1):
        m |= 1 << o
    if b >= 128:
        m |= _JSRE_OTHER
    return m


def _jsre_class(p: str, i: int, flags: str) -> tuple[int, int] | None:
    """``(mask, end)`` of the ``[...]`` class at ``p[i]``, or ``None`` on doubt.
    JS-accurate on the ``-`` rules: ``[a-z-_]`` holds a literal ``-`` (a ``-``
    right after a range, or next to a class escape, is literal)."""
    if "v" in flags:
        return None  # ``v``-mode class set syntax (nesting, ``&&``, ``--``) is not parsed
    n = len(p)
    j = i + 1
    neg = j < n and p[j] == "^"
    if neg:
        j += 1
    mask = full = 0
    opaque = False

    def item(k: int) -> tuple[str, object, int] | None:
        if p[k] == "\\":
            return _jsre_escape(p, k, flags, True)
        return "char", p[k], k + 1

    while j < n and p[j] != "]":
        got = item(j)
        if got is None or got[0] == "eps":
            return None
        kind, val, j = got
        if kind == "set":
            m, f, o = cast("tuple[int, int, bool]", val)
            mask |= m
            full |= f
            opaque = opaque or o
            continue
        lo = str(val)
        if j + 1 < n and p[j] == "-" and p[j + 1] != "]":
            nxt = item(j + 1)
            if nxt is None or nxt[0] == "eps":
                return None
            if nxt[0] == "char":
                hi = str(nxt[1])
                if ord(hi) < ord(lo):
                    return None
                mask |= _jsre_range_mask(lo, hi)
                j = nxt[2]
                continue
            # ``[a-\d]``: annex B reads the ``-`` and both sides literally.
            m, f, o = cast("tuple[int, int, bool]", nxt[1])
            mask |= _jsre_mask(lo + "-") | m
            full |= f
            opaque = opaque or o
            j = nxt[2]
            continue
        mask |= _jsre_mask(lo)
    if j >= n:
        return None
    if neg:
        if opaque:
            mask = _JSRE_ALL
        else:
            mask = (_JSRE_ASCII & ~mask) | (_JSRE_OTHER & ~full)
    return _jsre_fold(mask, flags), j + 1


_JSRE_BRACE_QUANT_RE: Final[re.Pattern[str]] = re.compile(r"\{(\d+)(?:(,)(\d*))?\}")


def _jsre_count_captures(p: str) -> int:
    """Number of capturing groups in ``p`` (escape and class aware)."""
    count = 0
    i = 0
    in_class = False
    while i < len(p):
        ch = p[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
        elif ch == "(" and (
            not p.startswith("(?", i) or (p.startswith("(?<", i) and not p.startswith(("(?<=", "(?<!"), i))
        ):
            count += 1
        i += 1
    return count


def _jsre_lengths(node: tuple) -> tuple[int, int | None]:
    """``(min, max)`` length of the strings ``node`` matches (``None`` = unbounded)."""
    kind = node[0]
    if kind == "atom":
        return 1, 1
    if kind in ("eps", "look"):
        return 0, 0
    if kind in ("seq", "alt"):
        parts = [_jsre_lengths(c) for c in node[1]]
        if not parts:
            return 0, 0
        if kind == "seq":
            hi_s: int | None = 0
            for _lo, hi in parts:
                hi_s = None if hi_s is None or hi is None else hi_s + hi
            return sum(lo for lo, _ in parts), hi_s
        his = [hi for _, hi in parts]
        return min(lo for lo, _ in parts), None if None in his else max(h for h in his if h is not None)
    _, child, lo, hi = node
    clo, chi = _jsre_lengths(child)
    return clo * lo, None if hi is None or chi is None else chi * hi


def _jsre_union(node: tuple) -> int:
    """Union of every atom mask in ``node``."""
    kind = node[0]
    if kind == "atom":
        atom_mask: int = node[1]
        return atom_mask
    if kind in ("seq", "alt"):
        m = 0
        for c in node[1]:
            m |= _jsre_union(c)
        return m
    if kind == "rep":
        return _jsre_union(node[1])
    return 0


def _jsre_backref_node(group: tuple, skippable: bool = False) -> tuple:
    """Superset model of a back reference to ``group``: one atom when the group
    always matches exactly one character, else a loop over every character the
    group can hold (the reference matches one fixed string of that alphabet).
    ``skippable``: the group may not take part (inside an alternation branch, an
    optional or ``*`` repeat, a lookaround), so the reference may match empty."""
    lo, hi = _jsre_lengths(group)
    union = _jsre_union(group)
    if skippable:
        lo = 0
    if hi == 0 or not union:
        return ("eps",)
    if lo == 1 and hi == 1:
        return ("atom", union)
    if hi == 1:
        return ("rep", ("atom", union), 0, 1)
    return ("rep", ("atom", union), 0 if lo == 0 else 1, None)


class _JsReParser:
    """Recursive-descent parser of one JS regex into nested tuples:
    ``("eps",)``, ``("atom", mask)``, ``("seq", [..])``, ``("alt", [..])``,
    ``("rep", node, min, max_or_None)``, ``("look", node)``. ``None`` from
    ``parse`` = not proven (syntax not understood)."""

    def __init__(self, pattern: str, flags: str) -> None:
        self.p = pattern
        self.flags = flags
        self.i = 0
        self.total_captures = _jsre_count_captures(pattern)
        self.next_capture = 0
        self.closed: dict[int, tuple] = {}
        self.names: dict[str, int] = {}
        self.skippable: set[int] = set()

    def parse(self) -> tuple | None:
        try:
            node = self.disjunction()
        except ValueError:
            return None
        if node is None or self.i != len(self.p):
            return None
        return node

    def disjunction(self) -> tuple | None:
        cap_before = self.next_capture
        alts = [self.alternative()]
        while self.i < len(self.p) and self.p[self.i] == "|":
            self.i += 1
            alts.append(self.alternative())
        if any(a is None for a in alts):
            return None
        if len(alts) > 1:
            # A group in one branch may not take part in the match: a reference
            # to it then matches the empty string.
            self.skippable.update(range(cap_before + 1, self.next_capture + 1))
            return ("alt", alts)
        return alts[0]

    def alternative(self) -> tuple | None:
        items: list[tuple] = []
        while self.i < len(self.p) and self.p[self.i] not in "|)":
            term = self.term()
            if term is None:
                return None
            items.append(term)
        return ("seq", items)

    def quantifier(self) -> tuple[int, int | None] | None:
        p, i = self.p, self.i
        if i >= len(p):
            return None
        if p[i] in "*+?":
            q = {"*": (0, None), "+": (1, None), "?": (0, 1)}[p[i]]
            self.i += 1
        else:
            m = _JSRE_BRACE_QUANT_RE.match(p, i)
            if m is None:
                return None
            lo = int(m.group(1))
            hi = lo if m.group(2) is None else (int(m.group(3)) if m.group(3) else None)
            if hi is not None and hi < lo:
                raise ValueError("bad range")
            q = (lo, hi)
            self.i = m.end()
        if self.i < len(p) and p[self.i] == "?":
            self.i += 1  # lazy: same language, same paths
        if self.i < len(p) and (p[self.i] in "*+?" or _JSRE_BRACE_QUANT_RE.match(p, self.i)):
            raise ValueError("double quantifier")
        return q

    def backref(self, num: int) -> tuple | None:
        """Node for ``\\num``: modelled from a closed group, empty for a forward
        or self reference (JS matches those as empty), ``None`` for a number
        with no group (a legacy octal escape: not proven)."""
        if num in self.closed:
            return _jsre_backref_node(self.closed[num], num in self.skippable)
        if num <= self.total_captures:
            return ("eps",)
        return None

    def term(self) -> tuple | None:
        p, i, flags = self.p, self.i, self.flags
        cap_before = self.next_capture
        c = p[i]
        atom: tuple | None
        if c in "^$":
            self.i += 1
            if "m" in flags:
                atom = ("eps",)
            else:
                atom = ("atom", _JSRE_START if c == "^" else _JSRE_END)
            quantifiable = False
        elif c == "(":
            look = p.startswith(("(?=", "(?!"), i)
            lookbehind = p.startswith(("(?<=", "(?<!"), i)
            capture: int | None = None
            if p.startswith("(?:", i):
                self.i += 3
            elif look:
                self.i += 3
            elif lookbehind:
                self.i += 4
            elif p.startswith("(?<", i):
                close = p.find(">", i + 3)
                name = p[i + 3 : close] if close > 0 else ""
                if not name or not all(ch.isalnum() or ch in "_$" for ch in name):
                    return None
                self.i = close + 1
                self.next_capture += 1
                capture = self.next_capture
                self.names[name] = capture
            elif p.startswith("(?", i):
                return None  # modifiers ``(?i:...)`` and anything else unknown
            else:
                self.i += 1
                self.next_capture += 1
                capture = self.next_capture
            inner = self.disjunction()
            if inner is None or self.i >= len(p) or p[self.i] != ")":
                return None
            self.i += 1
            if capture is not None:
                self.closed[capture] = inner
            if look or lookbehind:
                self.skippable.update(range(cap_before + 1, self.next_capture + 1))
                atom = ("look", inner)
                quantifiable = False
            else:
                atom = inner
                quantifiable = True
        elif c == ".":
            self.i += 1
            atom = ("atom", _JSRE_ALL)
            quantifiable = True
        elif c == "[":
            got = _jsre_class(p, i, flags)
            if got is None:
                return None
            atom = ("atom", got[0])
            self.i = got[1]
            quantifiable = True
        elif c == "\\":
            esc = _jsre_escape(p, i, flags, False)
            if esc is None:
                return None
            kind, val, self.i = esc
            quantifiable = True
            if kind == "eps":
                atom = ("eps",)
                quantifiable = False
            elif kind == "set":
                atom = ("atom", _jsre_fold(val[0], flags))  # type: ignore[index]
            elif kind == "backref":
                atom = self.backref(int(val))  # type: ignore[call-overload]
            elif kind == "named":
                if str(val) in self.names:
                    atom = self.backref(self.names[str(val)])
                elif self.total_captures:
                    atom = ("eps",)  # a reference to a group not yet closed
                else:
                    return None
            else:
                atom = ("atom", _jsre_fold(_jsre_mask(str(val)), flags))
            if atom is None:
                return None
        elif c in "*+?" or (c == "{" and _JSRE_BRACE_QUANT_RE.match(p, i)):
            return None  # nothing to repeat
        else:
            self.i += 1
            atom = ("atom", _jsre_fold(_jsre_mask(c), flags))
            quantifiable = True
        q = self.quantifier()
        if q is not None and q[0] == 0:
            self.skippable.update(range(cap_before + 1, self.next_capture + 1))
        if q is None:
            return atom
        if not quantifiable:
            return None
        return ("rep", atom, q[0], q[1])


class _JsReAutomaton:
    """Glushkov position automaton with one edge per (construct, pair): a loop
    adds its own back edges even when an inner loop already joined the same
    two positions, which is what makes ``(a*)*`` two-path ambiguous."""

    def __init__(self) -> None:
        self.masks: list[int] = [0]  # position 0 = start
        self.edges: list[tuple[int, int, int]] = []
        self.looks: list[tuple] = []

    def _link(self, srcs: list[int], dsts: list[int]) -> None:
        for s in srcs:
            for d in dsts:
                self.edges.append((s, d, len(self.edges)))
        if len(self.masks) > _JSRE_MAX_POSITIONS + 1 or len(self.edges) > _JSRE_WORK_BUDGET:
            raise ValueError("too large")

    def build(self, node: tuple) -> tuple[bool, list[int], list[int]]:
        kind = node[0]
        if kind == "eps":
            return True, [], []
        if kind == "look":
            self.looks.append(node[1])
            return True, [], []
        if kind == "atom":
            self.masks.append(node[1])
            if len(self.masks) > _JSRE_MAX_POSITIONS + 1:
                raise ValueError("too large")
            pos = len(self.masks) - 1
            return False, [pos], [pos]
        if kind == "seq":
            nullable = True
            first: list[int] = []
            last: list[int] = []
            for child in node[1]:
                cn, cf, cl = self.build(child)
                self._link(last, cf)
                if nullable:
                    first = first + cf
                last = cl + last if cn else cl
                nullable = nullable and cn
            return nullable, first, last
        if kind == "alt":
            nullable, first, last = False, [], []
            for child in node[1]:
                cn, cf, cl = self.build(child)
                nullable = nullable or cn
                first = first + cf
                last = last + cl
            return nullable, first, last
        # rep
        _, child, lo, hi = node
        if hi == 0:
            return True, [], []
        counted = (hi is not None and hi >= 2) or (hi is None and lo >= 2)
        top = lo if hi is None else hi
        if counted and ((not _jsre_has_choice(child) and top <= _JSRE_MAX_EXPANDED_COUNT) or top <= _JSRE_SMALL_COUNT):
            # A counted loop is expanded copy by copy (``X{3}`` = X X X; the
            # optional tail ``X{1,3}`` = X (X (X)?)?, one path per count, as the
            # engine counter has; ``X{2,}`` = X X X*), so ``(\d{3})+`` is not
            # read as the nested loop ``(\d+)+``. Only for a body with no choice
            # in it, or a count of at most _JSRE_SMALL_COUNT: copies of a body
            # WITH a choice form no cycle, so ``(a|a){25}`` (2^25 paths, 3.9 s
            # in node) would look linear. Every other count falls through to the
            # unbounded model below (a superset that sees that ambiguity).
            copies: list[tuple] = [child] * lo
            if hi is None:
                copies.append(("rep", child, 0, None))
            elif hi > lo:
                tail: tuple = ("rep", child, 0, 1)
                for _ in range(hi - lo - 1):
                    tail = ("rep", ("seq", [child, tail]), 0, 1)
                copies.append(tail)
            return self.build(("seq", copies))
        cn, cf, cl = self.build(child)
        if hi is None or hi >= 2:
            if lo >= 2 and cn:
                # At least two forced iterations of a body that can match empty:
                # each may be empty or not, a choice the unbounded model hides.
                raise ValueError("nullable counted body")
            self._link(cl, cf)
        return cn or lo == 0, cf, cl


def _jsre_has_choice(node: tuple) -> bool:
    """True iff ``node`` can match one input in more than one way locally: it
    holds an alternation, a lookaround, or a quantifier with min != max."""
    kind = node[0]
    if kind in ("eps", "atom"):
        return False
    if kind == "look":
        return True
    if kind == "alt":
        return True
    if kind == "seq":
        return any(_jsre_has_choice(c) for c in node[1])
    _, child, lo, hi = node
    return lo != hi or _jsre_has_choice(child)


def _jsre_has_candidate(node: tuple, inside_loop: bool = False) -> bool:
    """True iff a loop (max >= 2) holds a quantifier, an alternation or a
    lookaround: the nested shapes this proof is asked to judge."""
    kind = node[0]
    if kind in ("eps", "atom"):
        return False
    if kind == "look":
        return inside_loop or _jsre_has_candidate(node[1])
    if kind == "alt":
        if inside_loop and len(node[1]) > 1:
            return True
        return any(_jsre_has_candidate(c, inside_loop) for c in node[1])
    if kind == "seq":
        return any(_jsre_has_candidate(c, inside_loop) for c in node[1])
    _, child, _lo, hi = node
    if inside_loop:
        return True
    return _jsre_has_candidate(child, hi is None or hi >= 2)


def _jsre_sccs(n: int, succ: list[list[int]]) -> list[int]:
    """Iterative Tarjan: component id of every node ``0..n-1``."""
    index = [0] * n
    low = [0] * n
    on_stack = [False] * n
    comp = [-1] * n
    seen = [False] * n
    stack: list[int] = []
    counter = 0
    comps = 0
    for root in range(n):
        if seen[root]:
            continue
        work = [(root, 0)]
        while work:
            v, k = work.pop()
            if k == 0:
                seen[v] = True
                index[v] = low[v] = counter
                counter += 1
                stack.append(v)
                on_stack[v] = True
            recursed = False
            while k < len(succ[v]):
                w = succ[v][k]
                k += 1
                if not seen[w]:
                    work.append((v, k))
                    work.append((w, 0))
                    recursed = True
                    break
                if on_stack[w]:
                    low[v] = min(low[v], index[w])
            if recursed:
                continue
            if low[v] == index[v]:
                while True:
                    w = stack.pop()
                    on_stack[w] = False
                    comp[w] = comps
                    if w == v:
                        break
                comps += 1
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
    return comp


def _jsre_automaton_is_linear(auto: _JsReAutomaton) -> bool:
    """True iff the automaton has neither EDA nor IDA (see the block comment)."""
    m = len(auto.masks)
    masks = auto.masks
    out: list[list[tuple[int, int]]] = [[] for _ in range(m)]
    for s, d, e in auto.edges:
        out[s].append((d, e))
    work = 0
    # EDA: pair graph over positions 1..m-1, reached from the diagonal.
    pid: dict[tuple[int, int], int] = {}
    pairs: list[tuple[int, int]] = []
    succ: list[list[int]] = []
    off_edges: list[tuple[int, int]] = []
    todo: list[int] = []
    for p in range(1, m):
        pid[(p, p)] = len(pairs)
        pairs.append((p, p))
        succ.append([])
        todo.append(pid[(p, p)])
    while todo:
        u = todo.pop()
        p, q = pairs[u]
        for p1, e1 in out[p]:
            for q1, e2 in out[q]:
                work += 1
                if work > _JSRE_WORK_BUDGET:
                    return False
                if not masks[p1] & masks[q1]:
                    continue
                key = (p1, q1)
                v = pid.get(key)
                if v is None:
                    v = len(pairs)
                    pid[key] = v
                    pairs.append(key)
                    succ.append([])
                    todo.append(v)
                succ[u].append(v)
                if e1 != e2:
                    off_edges.append((u, v))
    comp = _jsre_sccs(len(pairs), succ)
    diag_comps = {comp[pid[(p, p)]] for p in range(1, m)}
    for u, v in off_edges:
        if comp[u] == comp[v] and comp[u] in diag_comps:
            return False
    # IDA: p != q, both on a cycle, q reachable from p, and one word w with
    # p->p, p->q and q->q (triple product from (p, p, q) to (p, q, q)).
    nfa_succ = [[d for d, _ in out[p]] for p in range(m)]
    ncomp = _jsre_sccs(m, nfa_succ)
    sizes: dict[int, int] = {}
    for c in ncomp:
        sizes[c] = sizes.get(c, 0) + 1
    cyclic = [sizes[ncomp[p]] > 1 or p in nfa_succ[p] for p in range(m)]
    for p in range(1, m):
        if not cyclic[p]:
            continue
        reach = {p}
        stack = [p]
        while stack:
            x = stack.pop()
            for y in nfa_succ[x]:
                if y not in reach:
                    reach.add(y)
                    stack.append(y)
        for q in reach:
            # Same-SCC pairs need no search: with no EDA (checked above) paths
            # inside one SCC are unique, and p->p, p->q, q->q on w plus a path
            # q->p on u would give p two distinct loops on w w u (one through
            # p, one through q after the first w), which is an EDA.
            if q == p or q == 0 or not cyclic[q] or ncomp[q] == ncomp[p]:
                continue
            target = (p, q, q)
            seen = {(p, p, q)}
            frontier = [(p, p, q)]
            while frontier:
                x, y, z = frontier.pop()
                for x1, _ in out[x]:
                    for y1, _ in out[y]:
                        mxy = masks[x1] & masks[y1]
                        if not mxy:
                            continue
                        for z1, _ in out[z]:
                            work += 1
                            if work > _JSRE_WORK_BUDGET:
                                return False
                            if not mxy & masks[z1]:
                                continue
                            nxt = (x1, y1, z1)
                            if nxt == target:
                                return False
                            if nxt not in seen:
                                seen.add(nxt)
                                frontier.append(nxt)
    return True


def _jsre_node_is_linear(node: tuple) -> bool:
    """Build the automaton of ``node`` and prove it (and every lookaround body
    in it, judged as its own regex) free of EDA and IDA."""
    auto = _JsReAutomaton()
    try:
        _nullable, first, _last = auto.build(node)
        auto._link([0], first)
    except ValueError:
        return False
    if not _jsre_automaton_is_linear(auto):
        return False
    return all(_jsre_node_is_linear(look) for look in auto.looks)


# Fail-closed shape for a regex the parser refuses: a repeated group, or a
# repeated back reference (``(\w+)\1*`` is not modelled, so it is not proven).
_JSRE_RAW_REPEATED_GROUP_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:\)|\\[1-9]\d*|\\k<[^>]*>)\s*(?:[*+]|\{\d*,?\d*\})"
)


def js_regex_needs_redos_finding(pattern: str, flags: str) -> bool:
    """True iff the JS regex ``pattern`` (with ``flags``) holds a loop over a
    quantifier, an alternation or a lookaround that is NOT proven linear, or is
    not parsed at all while showing a repeated group (fail closed)."""
    return _js_regex_needs_redos_finding_cached(pattern, flags)


@functools.lru_cache(maxsize=4096)
def _js_regex_needs_redos_finding_cached(pattern: str, flags: str) -> bool:
    if len(pattern) > _JSRE_MAX_PATTERN:
        return bool(_JSRE_RAW_REPEATED_GROUP_RE.search(pattern))
    try:
        node = _JsReParser(pattern, flags).parse()
        if node is None:
            return bool(_JSRE_RAW_REPEATED_GROUP_RE.search(pattern))
        if not _jsre_has_candidate(node):
            return False
        return not _jsre_node_is_linear(node)
    except RecursionError:
        # Absurdly deep nesting in untrusted source: not proven, so judged like an
        # unparsed regex instead of crashing the scan of the whole file.
        return bool(_JSRE_RAW_REPEATED_GROUP_RE.search(pattern))


def _js_string_value(raw: str) -> str | None:
    """Value of a JS string literal body ``raw`` (``"\\\\d"`` is ``\\d``,
    ``"\\d"`` is ``d``), or ``None`` on a malformed escape."""
    out: list[str] = []
    i = 0
    n = len(raw)
    simple = {"n": "\n", "r": "\r", "t": "\t", "v": "\v", "f": "\f", "b": "\x08", "0": "\x00"}
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            return None
        e = raw[i + 1]
        if e in simple and not (e == "0" and i + 2 < n and raw[i + 2].isdigit()):
            out.append(simple[e])
            i += 2
        elif e == "x":
            h = raw[i + 2 : i + 4]
            if len(h) != 2 or not all(c in "0123456789abcdefABCDEF" for c in h):
                return None
            out.append(chr(int(h, 16)))
            i += 4
        elif e == "u":
            if raw.startswith("{", i + 2):
                close = raw.find("}", i + 3)
                h = raw[i + 3 : close] if close > 0 else ""
                if not h or not all(c in "0123456789abcdefABCDEF" for c in h) or int(h, 16) > 0x10FFFF:
                    return None
                out.append(chr(int(h, 16)))
                i = close + 1
            else:
                h = raw[i + 2 : i + 6]
                if len(h) != 4 or not all(c in "0123456789abcdefABCDEF" for c in h):
                    return None
                out.append(chr(int(h, 16)))
                i += 6
        elif e.isdigit():
            return None  # legacy octal: doubt
        else:
            out.append(e)
            i += 2
    return "".join(out)


def _js_scan_quoted(line: str, i: int) -> int | None:
    """Index just past the string / template literal opening at ``line[i]``,
    or ``None`` when it does not close on the line."""
    quote = line[i]
    j = i + 1
    while j < len(line):
        if line[j] == "\\":
            j += 2
            continue
        if line[j] == quote:
            return j + 1
        j += 1
    return None


def _js_regexp_call_args(line: str, k: int) -> tuple[int, int, str, str | None, int] | None:
    """Parse ``RegExp(`` arguments starting at ``line[k]`` (just past ``(``):
    ``(span_start, span_end, pattern, flags_or_None, close_end)`` when the first
    argument is string literals joined by ``+`` only (``String.raw`` allowed, no
    ``${}``), else ``None``. ``flags`` is ``None`` when the second argument is
    not a plain literal."""
    n = len(line)
    parts: list[str] = []
    span_start = span_end = -1
    j = k
    while True:
        while j < n and line[j].isspace():
            j += 1
        raw_prefix = line.startswith("String.raw`", j)
        if raw_prefix:
            j += len("String.raw")
        if j >= n or line[j] not in '"\x27`':
            return None
        end = _js_scan_quoted(line, j)
        if end is None:
            return None
        body = line[j + 1 : end - 1]
        if line[j] == "`" and "${" in body:
            return None
        value = body if raw_prefix else _js_string_value(body)
        if value is None:
            return None
        parts.append(value)
        if span_start < 0:
            span_start = j + 1
        span_end = end - 1
        j = end
        while j < n and line[j].isspace():
            j += 1
        if j < n and line[j] == "+":
            j += 1
            continue
        break
    flags: str | None = ""
    if j < n and line[j] == ",":
        j += 1
        while j < n and line[j].isspace():
            j += 1
        if j < n and line[j] in '"\x27':
            end = _js_scan_quoted(line, j)
            if end is None:
                return None
            flags = line[j + 1 : end - 1]
            j = end
        else:
            flags = None
            depth = 0
            while j < n and not (line[j] == ")" and depth == 0):
                depth += line[j] == "("
                depth -= line[j] == ")"
                j += 1
        while j < n and line[j].isspace():
            j += 1
    if j >= n or line[j] != ")":
        return None
    return span_start, span_end, "".join(parts), flags, j + 1


def js_line_regexes(line: str) -> tuple[list[tuple[int, int, str, str | None, str, bool]], bool]:
    """Every complete regex on one JS/TS ``line``: ``(span_start, span_end,
    pattern, flags, text, escapes)`` for each slash literal in regex position
    and each ``RegExp(...)`` / ``new RegExp(...)`` whose first argument is
    string literals only (``span`` = the pattern text inside the line,
    ``escapes`` = the literal is turned back into text by ``.source`` /
    ``toString``). Strings and comments are skipped. The flag is ``False`` on
    any doubt (an unterminated literal, a ``${}`` template, a RegExp call with a
    dynamic argument): callers that CLEAR must then clear nothing."""
    found: list[tuple[int, int, str, str | None, str, bool]] = []
    ok = True
    i = 0
    n = len(line)
    prev = ""
    prev_word = ""
    while i < n:
        ch = line[i]
        if ch.isspace():
            i += 1
            continue
        if line.startswith("//", i):
            break
        if line.startswith("/*", i):
            close = line.find("*/", i + 2)
            if close < 0:
                break
            i = close + 2
            continue
        if ch in '"\x27`':
            end = _js_scan_quoted(line, i)
            if end is None:
                ok = False
                break
            if ch == "`" and "${" in line[i:end]:
                ok = False
            prev, prev_word = '"', ""
            i = end
            continue
        if ch == "/":
            if prev == "" or prev in _JS_REGEX_POSITION_CHARS or (prev == "w" and prev_word in _JSRE_REGEX_KEYWORDS):
                j = i + 1
                in_class = False
                while j < n:
                    c = line[j]
                    if c == "\\":
                        j += 2
                        continue
                    if c == "[":
                        in_class = True
                    elif c == "]":
                        in_class = False
                    elif c == "/" and not in_class:
                        break
                    j += 1
                if j >= n:
                    ok = False
                    break
                k = j + 1
                while k < n and (line[k].isalnum() or line[k] in "_$"):
                    k += 1
                escapes = bool(re.match(r"\s*(?:\.\s*source\b|\.\s*toString\b)", line[k:]))
                found.append((i + 1, j, line[i + 1 : j], line[j + 1 : k], line[i:k], escapes))
                prev, prev_word = ")", ""
                i = k
                continue
            prev, prev_word = "/", ""
            i += 1
            continue
        if ch.isalnum() or ch in "_$":
            j = i
            while j < n and (line[j].isalnum() or line[j] in "_$"):
                j += 1
            word = line[i:j]
            # ``globalThis.RegExp(`` / ``window.RegExp(`` is the same constructor.
            if word == "RegExp":
                k = j
                while k < n and line[k].isspace():
                    k += 1
                if k < n and line[k] == "(":
                    args = _js_regexp_call_args(line, k + 1)
                    if args is None:
                        ok = False
                    else:
                        s0, s1, pattern, flags, close = args
                        if flags is None:
                            ok = False
                        found.append((s0, s1, pattern, flags, line[i:close], False))
                        prev, prev_word = ")", ""
                        i = close
                        continue
            prev, prev_word = "w", word
            i = j
            continue
        prev, prev_word = ch, ""
        i += 1
    return found, ok


def js_regex_redos_matches(line: str) -> list[str]:
    """Source text of every regex on the JS/TS ``line`` that needs a REGEX_DOS
    finding (see ``js_regex_needs_redos_finding``). A RegExp call whose flags
    are not a plain literal is judged under ``iu`` (the widest folding)."""
    found, _ok = js_line_regexes(line)
    return [
        text
        for _s0, _s1, pattern, flags, text, _esc in found
        if js_regex_needs_redos_finding(pattern, "iu" if flags is None else flags)
    ]


_SUDO_WORD_RE: Final[re.Pattern[str]] = re.compile(r"\bsudo\b", re.IGNORECASE)
_SUDO_PROSE_NEXT_RE: Final[re.Pattern[str]] = re.compile(r"\s+(?:or|and|too|is|are|does|when|if|then)\b", re.IGNORECASE)
_EXEC_WORD_LIST_RE: Final[re.Pattern[str]] = re.compile(r"(?:fork|spawn|exec|child_process)\b")


def _sudo_only_prose(line: str) -> bool:
    """True iff every ``sudo`` on ``line`` is followed by an English function word (issue #347): the word
    names a command in a sentence, it is not the command being run."""
    hits = list(_SUDO_WORD_RE.finditer(line))
    return bool(hits) and all(_SUDO_PROSE_NEXT_RE.match(line, h.end()) for h in hits)


_EXEC_WORD_RE: Final[re.Pattern[str]] = re.compile(r"\b(?:fork|spawn|exec|child_process)\b")
_STRING_QUOTES: Final[str] = "\"'`"


def _exec_words_all_quoted(line: str, match: str) -> bool:
    """True iff every fork/spawn/exec/child_process word inside ``match`` is a whole quoted string literal
    (issue #333): a table of command names, not a call. One bare word makes it False."""
    at = line.find(match)
    words = list(_EXEC_WORD_RE.finditer(match))
    if at < 0 or not words:
        return False
    for w in words:
        i, j = at + w.start(), at + w.end()
        before = line[i - 1] if i > 0 else ""
        after = line[j] if j < len(line) else ""
        if not before or before not in _STRING_QUOTES or after != before:
            return False
    return True


_CRONTAB_COMPARE_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?:[!=]==?\s*|\bcase\s+)(["\x27])crontab\1|(["\x27])crontab\2\s*[!=]==?""", re.IGNORECASE
)


def _crontab_only_compared(line: str) -> bool:
    """True iff every ``crontab`` on ``line`` is a quoted operand of ``===``, ``!==``, ``==``, ``!=`` or a
    ``case`` label (issue #346): a string comparison that names the command, not a write to a crontab."""
    if not _CRONTAB_COMPARE_RE.search(line):
        return False
    return "crontab" not in _CRONTAB_COMPARE_RE.sub("", line).lower()


_REGEX_SOURCE_SPLICE_RE: Final[re.Pattern[str]] = re.compile(r"\.\s*(?:source|toString)\b")


def _redos_match_in_proven_linear_regex(line: str, match: str, source: str = "") -> bool:
    """True iff a catalog REGEX_DOS ``match`` on the JS/TS ``line`` sits inside a regex that the
    automaton proof clears, and EVERY regex on the line is cleared too. Any doubt (a regex that
    does not parse, a ``${}`` template, a match outside a regex span) returns False so the
    finding keeps firing (issue #344)."""
    if not match or _REGEX_SOURCE_SPLICE_RE.search(source):
        # A regex re-read as text (``.source`` / ``toString``) anywhere in the file can be
        # spliced into another pattern, so its own linearity proves nothing.
        return False
    found, ok = js_line_regexes(line)
    if not ok or not found or js_regex_redos_matches(line):
        return False
    start = 0
    seen = False
    while True:
        at = line.find(match, start)
        if at < 0:
            break
        seen = True
        if not any(s0 <= at and at + len(match) <= s1 for s0, s1, *_rest in found):
            return False
        start = at + 1
    return seen


# Split a first-argument expression into its string-literal parts (contents)
# and verify every gap between them is provably-inert filler. A single quote /
# double quote / backtick opens a literal; ``+`` and identifiers live between.
_REGEXP_STRING_PART_RE: Final[re.Pattern[str]] = re.compile(
    r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|`((?:[^`\\]|\\.)*)`"
)


def _blank_quoted_regexp_literals(arg: str) -> str:
    """``arg`` with the text of every single- and double-quoted literal emptied (``""``).
    Issue 356: only code can name a request source, so the user-source search must not read a
    flag name such as ``"--body"``. A template literal is consumed whole and kept as written,
    so an apostrophe or quote inside it can never pair with a later quote and hide a
    ``${req.body}`` hole between them."""
    return _REGEXP_STRING_PART_RE.sub(lambda m: m.group(0) if m.group(3) is not None else '""', arg)


# Neutral single-char placeholder for an identifier gap when assembling the
# concatenation skeleton. A literal control char participates structurally like
# any other literal char, so a nesting assembled ACROSS the concatenation
# (``'(' + a + '+)+'`` → ``(\x01+)+``) is still detected, while the placeholder
# itself can never CREATE a group/quantifier/alternation.
_REGEXP_ASSEMBLY_PLACEHOLDER: Final[str] = "\x01"
# An identifier (a real, unknown runtime value) inside a concatenation gap. A
# gap that contains one contributes the neutral placeholder to the skeleton; a
# gap that is ONLY the ``+`` operator / whitespace (two DIRECTLY-ADJACENT string
# literals) contributes nothing, so a catastrophic shape split across the ``+``
# between two literals (``"(a+)" + "+"`` → ``(a+)+``) is assembled and detected.
# (issue #91 FN-hole fix — the prior ``placeholder.join(parts)`` inserted a
# placeholder between EVERY literal pair, hiding literal-adjacent nesting.)
_REGEXP_IDENTIFIER_IN_GAP_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_$]")


def _new_regexp_call_first_arg(line: str) -> str | None:
    """Return the raw first-argument expression text of a ``new RegExp(...)`` /
    ``RegExp(...)`` call on ``line``, or ``None`` if the line is not such a
    call (or the call cannot be cleanly parsed — caller then keeps firing).

    Balanced-paren + string-aware scan: a ``)`` or ``,`` inside a string
    literal does not end the argument. The bare ``RegExp(`` form must not be
    glued to a preceding identifier char / ``.`` (so ``myRegExp(`` /
    ``foo.RegExp(`` do not count — only ``new RegExp(`` / ``= RegExp(`` /
    ``(RegExp(``)."""
    m = re.search(r"(?:\bnew\s+RegExp|(?<![.\w$])RegExp)\s*\(", line)
    if not m:
        return None
    # ``line`` may be a multi-line window (the matched line plus the lines a
    # multi-line call spills onto): the call must START on the matched line (the
    # first one), never on a later line — else a ``RegExp(`` on a following
    # line would vouch for an unrelated, non-RegExp match on the first line.
    first_newline = line.find("\n")
    if first_newline != -1 and m.start() > first_newline:
        return None
    i = m.end()  # index just past the opening "("
    depth = 1
    arg_start = i
    quote: str | None = None
    escaped = False
    first_arg_end: int | None = None
    while i < len(line):
        ch = line[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                if first_arg_end is None:
                    first_arg_end = i
                break
        elif ch == "," and depth == 1 and first_arg_end is None:
            first_arg_end = i
        i += 1
    if first_arg_end is None:
        return None
    return line[arg_start:first_arg_end]


# Template-literal interpolation ``${expr}`` (no nested braces). A ``\`` right
# before the ``$`` makes the ``${`` literal text, not an interpolation.
_TEMPLATE_INTERPOLATION_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\\)\$\{([^{}]*)\}")
_PLAIN_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_$][\w$]*")
# Opaque stand-in for a ``${...}`` that cannot be resolved to a same-file
# ``const NAME = "<string>"``. Unlike ``_REGEXP_ASSEMBLY_PLACEHOLDER`` (an
# identifier gap in a ``+`` concatenation, treated as inert) it is the WORST
# case: inside a quantified group it counts as a dangerous body
# (``_regex_body_is_dangerous``) because the runtime value may itself be a
# quantified token (``(?:${alt})*``), it can match any delimiter, and it is
# never a quantifier (the old ``{id}`` brace-quantifier misreading).
_REGEXP_OPAQUE_TEMPLATE_ATOM: Final[str] = "\x02"
# Max chain length of ``const A = `…${B}…`; const B = `…${C}…`;`` followed.
_CONST_RESOLVE_MAX_DEPTH: Final[int] = 3
# Lines (from the matched one) scanned for the end of a multi-line RegExp call.
_REGEXP_CALL_WINDOW_LINES: Final[int] = 40


def _js_unescape_backslashes(text: str) -> str:
    r"""JS-unescape ONLY the escaped backslash (``\\`` → ``\``) of a string /
    template literal's source text. In ``"\\."`` the string VALUE — what the
    RegExp engine sees — is ``\.`` (an escaped dot); analysing the raw source
    would misread ``\\+`` as "escaped backslash then a real quantifier"."""
    return text.replace("\\\\", "\\")


def _resolve_template_literal(content: str, source: str, depth: int) -> str:
    """Return the runtime value of a backtick literal's ``content``:
    backslash-unescaped text with each ``${NAME}`` replaced by the same-file
    ``const NAME`` string it names, or by ``_REGEXP_OPAQUE_TEMPLATE_ATOM`` when
    it cannot be resolved (non-identifier expression, unknown / redeclared name,
    non-literal initialiser, or recursion deeper than the cap)."""
    pieces: list[str] = []
    cursor = 0
    for m in _TEMPLATE_INTERPOLATION_RE.finditer(content):
        pieces.append(_js_unescape_backslashes(content[cursor : m.start()]))
        expr = m.group(1).strip()
        value = _resolve_const_string(expr, source, depth + 1) if _PLAIN_IDENTIFIER_RE.fullmatch(expr) else None
        pieces.append(_REGEXP_OPAQUE_TEMPLATE_ATOM if value is None else value)
        cursor = m.end()
    pieces.append(_js_unescape_backslashes(content[cursor:]))
    return "".join(pieces)


# Quoted / backtick string literal; capture groups 1 (double), 2 (single), 3 (backtick).
_STRING_LITERAL_PATTERN: Final[str] = r"(?:\"((?:[^\"\\\n]|\\.)*)\"|'((?:[^'\\\n]|\\.)*)'|`((?:[^`\\]|\\.)*)`)"
_JS_IDENT_PATTERN: Final[str] = r"[A-Za-z_$][\w$]*"
# ``var A, B, C;`` / ``let A, B;`` — a declaration list with NO initialiser (esbuild's hoisted form).
_NO_INIT_DECL_LIST_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<![\w$.])(?:var|let)\s+({_JS_IDENT_PATTERN}(?:\s*,\s*{_JS_IDENT_PATTERN})*)\s*;"
)
# ``(...)`` followed by ``=>`` or ``{`` — a parameter list (or an ``if (...) {`` head, skipped below).
_PARAM_LIST_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<![\w$.])({_JS_IDENT_PATTERN})?\s*\(((?:[^()]|\([^()]*\))*)\)\s*(?:=>|\{{)"
)
# Plain-read context of an identifier occurrence: punctuation / read-keyword before, punctuation (never a word,
# ``=`` or ``=>``) after. ``{`` before is deliberately absent (object shorthand / destructuring / import / export).
_READ_PREV_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:[(,=+\-*/%?:!&|<>^~\[]|(?<![\w$.])(?:return|typeof|void|await|case|yield))\s*$"
)
_READ_NEXT_RE: Final[re.Pattern[str]] = re.compile(r"\s*(?:[),;.\]}?:+\-*/%<>&|^]|[!=]==?|$)")

_NON_PARAM_HEAD_KEYWORDS: Final[frozenset[str]] = frozenset({"if", "while", "for", "switch", "with"})


def _identifier_positions(ident: str, text: str, base: int = 0) -> set[int]:
    """Absolute start offsets of the whole-word identifier ``ident`` in ``text`` (``base`` = ``text``'s own offset)."""
    return {base + m.start() for m in re.finditer(rf"(?<![\w$.]){ident}(?![\w$])", text)}


def _bundled_var_literal_match(ident: str, source: str) -> re.Match[str] | None:
    """Match of the single bare ``NAME = "<literal>";`` write of a hoisted ``var`` name, else ``None``.

    Why: an esbuild bundle turns every top-level ``const NAME = "…"`` into a name in one
    ``var A, B, NAME;`` list (no initialiser) plus one bare ``NAME = "…";`` statement in an
    init function, so a ``const``-only resolver made every bundled constant opaque and a
    provably linear regex fired REGEX_DOS. The same shape is also plain hand-written ES5, so
    it is accepted only through an ALLOWLIST: every identifier occurrence of ``NAME`` (whole
    word, not a ``.``-property) must be exactly one of the single declaration, the single
    bare assignment, a ``${NAME}`` interpolation, or a plain read (punctuation or a
    ``return``/``typeof``-style keyword on each side). Anything else — a second write, a
    destructuring / ``for…of|in`` / import / parameter binding, a ``globalThis.NAME`` write
    — returns ``None`` so the regex keeps firing."""
    listed: set[int] = set()
    for lm in _NO_INIT_DECL_LIST_RE.finditer(source):
        listed |= _identifier_positions(ident, lm.group(1), lm.start(1))
    declared = set(listed)
    for dm in re.finditer(rf"(?<![\w$.])(?:const|let|var|function\*?|class)\s+({ident})(?![\w$])", source):
        declared.add(dm.start(1))
    # A keyword line naming NAME anywhere (``var x = 1, NAME;``, ``const {NAME} = o``) is a declaration too,
    # and so is an ``import … from`` clause (it may span several lines).
    for km in re.finditer(r"(?<![\w$.])(?:const|let|var)\b[^;\n]*|(?<![\w$.])import\b[^;'\"]*?\bfrom\b", source):
        declared |= _identifier_positions(ident, km.group(0), km.start())
    if len(declared) != 1 or not listed:
        return None
    # NAME written through the global object (a top-level ``var`` is a global property in a script).
    if re.search(
        rf"(?<![\w$.])(?:globalThis|window|self|global|this)\s*(?:\?\.|\.)\s*{ident}(?![\w$])"
        rf"|\[\s*['\"`]{ident}['\"`]\s*\]",
        source,
    ):
        return None
    write_patterns = (
        rf"(?<![\w$.]){ident}\s*=(?![=>])",
        rf"(?<![\w$.]){ident}\s*(?:\*\*|<<|>>>|>>|&&|\|\||\?\?|[-+*/%&|^])=(?!=)",
        rf"(?<![\w$.]){ident}\s*(?:\+\+|--)",
        rf"(?:\+\+|--)\s*{ident}(?![\w$])",
        rf"\[[^\];]*(?<![\w$.]){ident}(?![\w$])[^\];]*\]\s*=(?![=>])",
        rf"\{{[^}};]*(?<![\w$.]){ident}(?![\w$])[^}};]*\}}\s*=(?![=>])",
    )
    if sum(len(re.findall(p, source)) for p in write_patterns) != 1:
        return None
    if re.search(rf"(?<![\w$.]){ident}\s*=>", source):
        return None
    for pm in _PARAM_LIST_RE.finditer(source):
        if pm.group(1) not in _NON_PARAM_HEAD_KEYWORDS and _identifier_positions(ident, pm.group(2)):
            return None
    am = re.search(
        rf"(?:^|(?<=[;{{}}]))[ \t]*{ident}[ \t]*=[ \t]*{_STRING_LITERAL_PATTERN}[ \t]*(?:;|$)",
        source,
        re.MULTILINE,
    )
    if am is None:
        return None
    assigned = min(_identifier_positions(ident, am.group(0), am.start()))
    allowed = declared | {assigned}
    for p in sorted(_identifier_positions(ident, source)):
        if p in allowed:
            continue
        before = source[max(0, p - 12) : p]
        after = source[p + len(ident) : p + len(ident) + 8]
        if re.search(r"\$\{\s*$", before) and re.match(r"\s*\}", after):
            continue
        if _READ_PREV_RE.search(before) and _READ_NEXT_RE.match(after):
            continue
        return None
    return am


_DYNAMIC_CODE_CALL_RE: Final[re.Pattern[str]] = re.compile(r"(?<![\w$])(?:eval|Function)\s*\(")


def _blank_string_element_lines(source: str) -> str:
    """``source`` with every line that is ONE complete quoted string literal (see ``_quoted_line_content``) replaced
    by spaces of the same length, so every offset still lines up with ``source``.

    Why: ``'const id = look()'`` as an element of a string array that is run later with ``node -e`` is code for
    another process, not a declaration in this file; counting it made a unique ``const id = "<literal>"`` look
    redeclared. Only a whole-line string is blanked, and never one holding ``${`` (it may be the text of a multi-line
    template whose ``${}`` is real code): a line holding any code (``x = 'a'; let id = u; y = 'b'``, a
    regex literal followed by a declaration, a template) is left untouched and counts as before."""
    return "\n".join(
        " " * len(line) if "${" not in line and _quoted_line_content(line) is not None else line
        for line in source.split("\n")
    )


def _resolve_const_string(name: str, source: str, depth: int) -> str | None:
    """Value of the file-level ``const NAME = "<string>"`` (single-quote,
    double-quote or backtick literal; a ``: string`` annotation is allowed), or
    of an esbuild-hoisted ``var NAME;`` written once by ``NAME = "<string>";``
    (see ``_bundled_var_literal_match``), or ``None`` on any doubt: ``NAME``
    declared more than once (``const`` / ``let`` / ``var`` — shadowing), the
    initialiser is not a bare string literal (a ``+`` concatenation, a call), or
    ``depth`` exceeds the cap."""
    if depth > _CONST_RESOLVE_MAX_DEPTH or not source:
        return None
    ident = re.escape(name)
    # esbuild bundles hoist every const into a `var A, B;` list assigned once later, so a const-only
    # resolver turned each bundled constant opaque (REGEX_DOS false positive). That accepted shape also
    # matches hand-written ES5, not only esbuild output, so the helper's occurrence ALLOWLIST (declaration,
    # one bare assignment, ${NAME}, plain reads) is what keeps every unprovable shape unresolved and firing.
    m: re.Match[str] | None = None
    # WHY the const path counts and searches on text with the whole-line string elements blanked: a declaration
    # spelled in a line that is only a quoted string (script text for another process) is not a declaration in this
    # file. WHY only here and not in ``_bundled_var_literal_match``: a ``var`` can be rebound through a sloppy-mode
    # string (``eval("NAME = x")``), so that helper must keep seeing every string mention of NAME and fail closed; a
    # ``const`` cannot be.
    # A file with a direct ``eval(`` or a ``Function(`` / ``new Function(`` call can run a string-array element in a
    # nested scope, where its ``var id`` shadows the outer const: no line is discounted there (fails toward firing).
    code = source if _DYNAMIC_CODE_CALL_RE.search(source) else _blank_string_element_lines(source)
    if len(re.findall(rf"(?<![\w$.])(?:const|let|var)\s+{ident}(?![\w$])", code)) == 1:
        m = re.search(
            rf"(?<![\w$.])const\s+{ident}\s*(?::\s*string\s*)?=\s*{_STRING_LITERAL_PATTERN}[ \t]*(?:;|$)",
            code,
            re.MULTILINE,
        )
    if m is None:
        m = _bundled_var_literal_match(ident, source)
    if m is None:
        return None
    if m.group(3) is not None:
        return _resolve_template_literal(m.group(3), source, depth)
    return _js_unescape_backslashes(m.group(1) if m.group(1) is not None else m.group(2))


_REGEXP_CALL_NAME_RE: Final[re.Pattern[str]] = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(")
_REGEXP_CONST_TERNARY_RE: Final[re.Pattern[str]] = re.compile(
    r"""\(\s*[\w$.\s!]+\?\s*(?:([A-Za-z_$][\w$]*)\s*:\s*(?:""|\x27\x27)|(?:""|\x27\x27)\s*:\s*([A-Za-z_$][\w$]*))\s*\)"""
)
_ESCAPE_BODY_WINDOW: Final[int] = 400


def _is_regex_escape_function(name: str, source: str) -> bool:
    """True iff ``name`` is defined ONCE in ``source`` as a function whose body replaces every regex
    metacharacter with a backslash-prefixed copy (a ``.replace`` over the metacharacter class with ``$&``), so its
    result can carry no quantifier or group."""
    ident = re.escape(name)
    defs = list(re.finditer(rf"(?<![\w$.])(?:function\s+{ident}\b|(?:const|let|var)\s+{ident}\s*=)", source))
    if len(defs) != 1:
        return False
    body = source[defs[0].end() : defs[0].end() + _ESCAPE_BODY_WINDOW]
    return bool(re.search(r"\.replace(?:All)?\s*\(", body)) and "\\$&" in body and "[.*+?^" in body


def _normalize_escaped_regexp_arg(arg: str, source: str) -> str | None:
    """``arg`` with each call of a proven escape function replaced by an opaque identifier and each
    ``(cond ? CONST : "")`` replaced by the string value of the linear constant. ``None`` when a ternary
    constant cannot be resolved or has a catastrophic shape; anything else is left for the plain-filler check."""
    out = arg
    pos = 0
    while True:
        m = _REGEXP_CALL_NAME_RE.search(out, pos)
        if m is None:
            break
        if not _is_regex_escape_function(m.group(1), source):
            pos = m.end()
            continue
        depth = 1
        j = m.end()
        while j < len(out) and depth:
            depth += {"(": 1, ")": -1}.get(out[j], 0)
            j += 1
        if depth:
            return None
        out = out[: m.start()] + " ESCAPED " + out[j:]
        pos = m.start() + len(" ESCAPED ")
    while True:
        t = _REGEXP_CONST_TERNARY_RE.search(out)
        if t is None:
            break
        name = t.group(1) or t.group(2)
        value = _resolve_const_string(name, source, 0)
        if value is None or _regex_has_catastrophic_shape(value, delimiter_anchored_ok=True):
            return None
        out = out[: t.start()] + json.dumps(value) + out[t.end() :]
    return out


def _regexp_group_scan(text: str) -> tuple[bool, bool]:
    """``(balanced, quantified_placeholder)`` for a regex source ``text``: whether its
    parentheses balance (escapes and ``[...]`` classes skipped), and whether a group that holds
    the assembly placeholder (an unknown identifier value) is itself quantified by ``+``, ``*``
    or ``{``. Issue 360: a literal fragment such as ``"^( "`` is not a whole regex, so it is
    judged inside the assembled skeleton only; but a quantified group around an unknown value
    (``"(" + X + ")+"``) stays a finding, because the value may carry a quantifier."""
    stack: list[bool] = []
    in_class = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
        elif ch == "(":
            stack.append(False)
        elif ch == ")":
            if not stack:
                return False, False
            holds = stack.pop()
            if holds and text[i + 1 : i + 2] in ("+", "*", "{"):
                return True, True
            if stack and holds:
                stack[-1] = True
        elif ch == _REGEXP_ASSEMBLY_PLACEHOLDER and stack:
            stack[-1] = True
        i += 1
    return not stack, False


def _new_regexp_is_provably_linear(line: str, source: str = "") -> bool:
    r"""True iff a ``new RegExp(...)`` / ``RegExp(...)`` call on ``line`` is a
    provably-LINEAR dynamically-built regex (issue #91): first arg is string
    literals + ``+``-joined non-user identifiers, with NO catastrophic shape in
    any literal part NOR in the assembled skeleton. Returns False (→ the match
    keeps firing) on ANY doubt: a regex literal, a user/request source, a
    non-identifier filler, or a catastrophic assembled shape.

    ``line`` is the matched line, optionally followed by the lines a multi-line
    call spills onto. ``source`` is the whole file, used to resolve
    ``${NAME}`` template interpolations against ``const NAME = "…"``."""
    arg = _new_regexp_call_first_arg(line)
    if arg is None:
        return False
    # issue #345 — an escaped dynamic part and a constant ternary are provably inert; judge the rest.
    arg = _normalize_escaped_regexp_arg(arg, source)
    if arg is None:
        return False
    # A user/request source anywhere in the pattern expression → attacker can
    # supply a catastrophic pattern even with no visible nesting → fire. Issue 356: only CODE can
    # name a request source; the text inside a QUOTED literal (a flag name such as "--body") is a
    # value, so it is blanked before the search. Template literals are kept whole, because a
    # ${...} hole in them is code (fail closed).
    if _REGEXP_USER_SOURCE_RE.search(_blank_quoted_regexp_literals(arg)):
        return False

    # Walk the concatenation, collecting each string-literal's inner content and
    # building the assembled skeleton. A gap BETWEEN two literals that contains
    # an identifier (an unknown runtime value) contributes a neutral placeholder;
    # a gap that is ONLY the ``+`` operator / whitespace (two DIRECTLY-ADJACENT
    # literals) contributes nothing, so the literals join directly and a nesting
    # split across the ``+`` (``"(a+)" + "+"`` → ``(a+)+``) is detected.
    literal_parts: list[str] = []
    skeleton_chunks: list[str] = []
    cursor = 0
    for sm in _REGEXP_STRING_PART_RE.finditer(arg):
        gap = arg[cursor : sm.start()]
        if not _REGEXP_PLAIN_FILLER_RE.match(gap):
            return False  # non-identifier filler (call / ternary / index) → fire
        if _REGEXP_IDENTIFIER_IN_GAP_RE.search(gap):
            skeleton_chunks.append(_REGEXP_ASSEMBLY_PLACEHOLDER)
        # The literal's first non-None capture group is its raw inner content.
        inner = next(g for g in sm.groups() if g is not None)
        # Client FP report (linear regexes built with template literals,
        # ``new RegExp(`…(?:\\.${id})*…`)``): analyse the string VALUE, not its
        # source text — backslash-unescape it and resolve ``${NAME}`` against
        # same-file ``const`` strings. An unresolvable ``${…}`` becomes an opaque
        # atom (never read as a ``{…}`` brace quantifier, never proof of
        # linearity). Quoted literals only need the backslash-unescape.
        if sm.group(3) is not None:
            inner = _resolve_template_literal(inner, source, 0)
        else:
            inner = _js_unescape_backslashes(inner)
        literal_parts.append(inner)
        skeleton_chunks.append(inner)
        cursor = sm.end()
    trailing = arg[cursor:]
    if not _REGEXP_PLAIN_FILLER_RE.match(trailing):
        return False
    if _REGEXP_IDENTIFIER_IN_GAP_RE.search(trailing):
        skeleton_chunks.append(_REGEXP_ASSEMBLY_PLACEHOLDER)
    if not literal_parts:
        # No string-literal part at all (e.g. ``RegExp(someVar)``): the entire
        # pattern is an unknown identifier — not provably linear → fire.
        return False

    # (a) Each individual literal part must be non-catastrophic. Issue 360: a part whose parentheses
    # do not balance is a fragment (``"^( "``, ``" )"``) that an identifier gap completes, not a whole
    # regex; its shape is judged inside the assembled skeleton (b) alone.
    for raw in literal_parts:
        if not _regexp_group_scan(raw)[0]:
            continue
        if _regex_has_catastrophic_shape(raw, delimiter_anchored_ok=True):
            return False
    # … and (b) the ASSEMBLED skeleton (literals joined directly, with a neutral
    # placeholder ONLY for an identifier gap) must be non-catastrophic, so a
    # nesting assembled across the ``+`` — whether the split point is an
    # identifier gap OR two directly-adjacent literals — is caught.
    skeleton = "".join(skeleton_chunks)
    if _regex_has_catastrophic_shape(skeleton, delimiter_anchored_ok=True):
        return False
    # (c) A group that holds an unknown identifier value and is itself quantified (``"(" + X + ")+"``)
    # is never provable: the value may carry a quantifier of its own.
    if _regexp_group_scan(skeleton)[1]:
        return False
    return True


# r04 obra FP iter (2026-05-28) — the SUPPLY_CHAIN ``window[…]=`` /
# ``globalThis[…]=`` pattern targets dynamic loading / injection of
# EXTERNAL code. Assigning a LOCAL value (an arrow function, a callback,
# a primitive) to a computed global property — e.g. a CDP page-binding
# callback ``window[BINDING+'_resolve'] = (id,r)=>{…}`` — does not load
# external code and is not a supply-chain vector.
_BENIGN_GLOBAL_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(r"(?:window|globalThis|self|global)\s*\[[^\]]+\]\s*=")
_EXTERNAL_CODE_LOAD_RE: Final[re.Pattern[str]] = re.compile(
    r"\beval\s*\(|\bfetch\s*\(|\baxios\b|\brequire\s*\(|\bimport\s*\(|"
    r"new\s+Function|\batob\s*\(|document\.write|\.innerHTML\b|https?://|"
    r"fromCharCode|\bunescape\s*\(",
    re.IGNORECASE,
)


def _is_benign_global_property_assignment(line: str) -> bool:
    """True iff a SUPPLY_CHAIN ``window[…]=`` / ``globalThis[…]=`` match
    assigns a LOCAL value (no external-code-load token on the line)."""
    if not _BENIGN_GLOBAL_ASSIGN_RE.search(line):
        return False
    return not _EXTERNAL_CODE_LOAD_RE.search(line)


def _regex_literal_end(source: str, pos: int) -> int | None:
    """End (after flags) of a regex literal opening at ``source[pos]`` (a slash), on
    the same line, or ``None`` when it does not close there. Issue #317: a quote or
    backtick inside a regex body must not open a phantom string in the lexer."""
    n = len(source)
    j = pos + 1
    in_class = False
    while j < n and source[j] != "\n":
        ch = source[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            k = j + 1
            while k < n and source[k] in "dgimsuyv":
                k += 1
            return k
        j += 1
    return None


def _ts_regex_position(toks: list[tuple[str, int, int]], source: str) -> bool:
    """True iff a slash after the tokens lexed so far starts a regex literal: the
    last non-comment token ends in one of ``_JS_REGEX_POSITION_CHARS`` or is the word
    ``return``, the token ends in ``=>`` (issue 359), or there is none."""
    for kind, start, end in reversed(toks):
        if kind == "comment":
            continue
        text = source[start:end]
        return text == "return" or text[-1:] in _JS_REGEX_POSITION_CHARS or source[max(end - 2, 0) : end] == "=>"
    return True


# Issue #267 (CREDENTIAL_DISCOVERY half) — a credential FILENAME literal that
# sits only in a deny-list is a name comparison, not discovery.
#
# WHY: the catalog pattern ``\.git-credentials\b`` fired MAJOR on
# ``const DENY = [".env", ".git-credentials"]; if (DENY.includes(name)) …``.
# A deny-list COMPARES names; a stealer READS files. So the filename literal is
# benign only when (a) it is a string element of an array / Set literal that is
# used in this file ONLY through ``.includes(`` / ``.has(`` / ``.indexOf(``
# membership tests, AND (b) the file contains NO read / enumeration / copy /
# exec / outbound-body sink ANYWHERE. The sink check is deliberately file-level
# and fails closed: one sink anywhere keeps the rule firing, because a stealer
# that reads ``home + '/' + n`` for ``n`` in the same list is the exact shape of
# the ctrl/discover.ts control. Anything the mini-lexer cannot tokenize or
# bracket-match also falls through to "fire".
_CRED_FILE_SINK_RE: Final[re.Pattern[str]] = re.compile(
    r"""
      \bread(?:File|dir|TextFile|Dir|Link)\w*          # readFile(Sync) / readdir(Sync) / Deno.readTextFile
    | \b(?:fs|fsp|promises)\s*\.\s*(?:promises\s*\.\s*)?read\w*   # fs.read / fs.promises.read*
    | \bcreateReadStream\b
    | \bopen\w*\s*\(                                    # open( / openSync( / opendir( / openAsBlob(
    | \bopendir\w*\b
    | \bglob(?:Sync|by)?\b                              # glob / globSync / globby
    | \bBun\s*\.\s*(?:file|\$)
    | \bDeno\s*\.\s*(?:open|readDir)
    | \b(?:copyFile|cp|sendFile)\w*\s*\(
    | \$\s*`                                            # zx / Bun shell template
    | \b(?:exec|spawn)\w*\s*\([^;]{0,300}?\b(?:cat|type|more|less|head|tail|base64|cp|curl|scp)\b
    | \b(?:fetch|axios(?:\.\w+)?|got(?:\.\w+)?|https?\.request|\.post|\.put)\s*\([^;]{0,400}?\b(?:body|data|formData|FormData)\b
    | \bnew\s+FormData\b
    """,
    re.VERBOSE | re.DOTALL,
)

_TS_LEX_RE: Final[re.Pattern[str]] = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<comment>//[^\n]*|/\*.*?\*/)
    | (?P<str>'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*")
    | (?P<tmpl>`(?:\\.|[^`\\])*`)
    | (?P<punct>[\[\](){},])
    | (?P<other>[^\s\[\](){},'"`/]+|/)
    """,
    re.VERBOSE | re.DOTALL,
)

_CRED_DECL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<export>\bexport\s+)?\b(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\s*"
    r"(?::[^=;]{0,80})?=\s*(?P<set>new\s+(?:Readonly)?Set(?:<[^<>]*>)?\s*\(\s*)?\Z"
)
_CRED_INLINE_SET_RE: Final[re.Pattern[str]] = re.compile(r"\bnew\s+(?:Readonly)?Set(?:<[^<>]*>)?\s*\(\s*\Z")
_CRED_MEMBERSHIP_TAIL_RE: Final[re.Pattern[str]] = re.compile(r"\s*\??\.\s*(?:includes|has|indexOf)\s*\(")
# End of the declaration statement: `;`, or a newline NOT followed by a token
# that would continue the expression (``.map(…)`` / ``(``/ ``[`` / operator).
_CRED_STMT_END_RE: Final[re.Pattern[str]] = re.compile(
    r"[ \t]*(?:as\s+const[ \t]*)?(?:;|(?://[^\n]*)?(?:\r?\n|\Z)(?!\s*(?:[.?(\[`+\-*]|/(?![/*]))))"
)


def _ts_lex(source: str) -> list[tuple[str, int, int]] | None:
    """Tokenize ``source`` into (kind, start, end); ``None`` when any char is unlexable (fail closed).
    A regex literal in regex position is one ``other`` token, so a quote inside it opens no string."""
    toks: list[tuple[str, int, int]] = []
    pos = 0
    while pos < len(source):
        if source[pos] == "/" and source[pos + 1 : pos + 2] not in ("/", "*") and _ts_regex_position(toks, source):
            rx_end = _regex_literal_end(source, pos)
            if rx_end is not None:
                toks.append(("other", pos, rx_end))
                pos = rx_end
                continue
        m = _TS_LEX_RE.match(source, pos)
        if m is None or m.end() == pos:
            return None
        kind = m.lastgroup or ""
        if kind != "ws":
            toks.append((kind, m.start(), m.end()))
        pos = m.end()
    return toks


def _innermost_array_around(source: str, toks: list[tuple[str, int, int]], offset: int) -> tuple[int, int] | None:
    """Token indexes (open, close) of the innermost ``[...]`` containing ``offset``; ``None`` on unbalanced brackets."""
    pairs = {"[": "]", "(": ")", "{": "}"}
    stack: list[tuple[str, int]] = []
    best: tuple[int, int] | None = None
    for i, (kind, start, _end) in enumerate(toks):
        if kind != "punct":
            continue
        ch = source[start]
        if ch in pairs:
            stack.append((ch, i))
        elif ch in ")]}":
            if not stack or pairs[stack[-1][0]] != ch:
                return None
            open_ch, open_i = stack.pop()
            if open_ch == "[" and toks[open_i][1] < offset < start and (best is None or open_i > best[0]):
                best = (open_i, i)
    return best if not stack else None


def _credential_literal_only_in_membership_list(source: str, line_idx: int, match: str) -> bool:
    """True iff EVERY occurrence of ``match`` on the line is a string element of an
    array / Set literal that is used here only for ``.includes/.has/.indexOf`` tests,
    and the file has no read / enumeration / exec / outbound-body sink anywhere."""
    lines = source.split("\n")
    if not match or not (0 <= line_idx < len(lines)) or _CRED_FILE_SINK_RE.search(source):
        return False
    line = lines[line_idx]
    line_start = sum(len(x) + 1 for x in lines[:line_idx])
    occurrences = [line_start + m.start() for m in re.finditer(re.escape(match), line)]
    toks = _ts_lex(source)
    if not occurrences or toks is None:
        return False
    return all(_offset_in_membership_list(source, toks, off) for off in occurrences)


def _offset_in_membership_list(source: str, toks: list[tuple[str, int, int]], offset: int) -> bool:
    span = _innermost_array_around(source, toks, offset)
    if span is None:
        return False
    open_i, close_i = span
    inside = toks[open_i + 1 : close_i]
    # Every element is a plain string literal (no ``${}`` interpolation); the
    # match sits inside one of them (not in a comment).
    for kind, start, end in inside:
        if kind == "punct" and source[start] == ",":
            continue
        if kind == "comment":
            continue
        if kind == "str" or (kind == "tmpl" and "${" not in source[start:end]):
            continue
        return False
    if not any(k in ("str", "tmpl") and s <= offset < e for k, s, e in inside):
        return False
    prefix = source[: toks[open_i][1]]
    after = source[toks[close_i][2] :]
    # Inline: ``[...].includes(x)`` / ``new Set([...]).has(x)``.
    if _CRED_MEMBERSHIP_TAIL_RE.match(re.sub(r"^\s*as\s+const", "", after)) and not _CRED_INLINE_SET_RE.search(prefix):
        return True
    inline_set = _CRED_INLINE_SET_RE.search(prefix)
    if inline_set and re.match(r"\s*\)", after) and _CRED_MEMBERSHIP_TAIL_RE.match(after[after.index(")") + 1 :]):
        return True
    # Named: ``const DENY = [...]`` / ``const DENY = new Set([...])``, not exported.
    decl = _CRED_DECL_RE.search(prefix[-300:])
    if decl is None or decl.group("export"):
        return False
    rest = after
    if decl.group("set"):
        close = re.match(r"\s*\)", rest)
        if close is None:
            return False
        rest = rest[close.end() :]
    if _CRED_STMT_END_RE.match(rest) is None:
        return False
    name_pos = len(prefix) - len(prefix[-300:]) + decl.start("name")
    return _name_used_only_for_membership(source, decl.group("name"), name_pos)


def _name_used_only_for_membership(source: str, name: str, decl_name_pos: int) -> bool:
    """Every reference to ``name`` besides its declaration is ``name.includes(`` / ``.has(`` / ``.indexOf(``; at least one exists."""
    uses = 0
    for m in re.finditer(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", source):
        if m.start() == decl_name_pos:
            continue
        if source[max(0, m.start() - 1) : m.start()] == ".":
            return False
        if _CRED_MEMBERSHIP_TAIL_RE.match(source[m.end() :]) is None:
            return False
        uses += 1
    return uses > 0


# Issue 382: a guard that refuses to read credential files names them in a regex. The regex compares a path;
# it is inert only when it is used here through ``.test(`` alone and the file reads or lists nothing at all.
_REGEX_TEST_TAIL_RE: Final[re.Pattern[str]] = re.compile(r"\s*\.\s*test\s*\(")
_REGEX_DECL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<export>\bexport\s+)?\bconst\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::\s*RegExp\s*)?=\s*\Z"
)


def _credential_name_only_in_tested_regex(source: str, line_idx: int, match: str) -> bool:
    """True iff every occurrence of ``match`` on the line is inside a regex literal that is used only for
    ``.test(``, inline or through a ``const`` that is not exported, in a file with no read, listing, exec
    or outbound-body sink."""
    lines = source.split("\n")
    if not match or not (0 <= line_idx < len(lines)) or _CRED_FILE_SINK_RE.search(source):
        return False
    line_start = sum(len(x) + 1 for x in lines[:line_idx])
    offsets = [line_start + m.start() for m in re.finditer(re.escape(match), lines[line_idx])]
    toks = _ts_lex(source)
    if not offsets or toks is None:
        return False
    for offset in offsets:
        # The lexer gives a regex literal as one "other" token; a division sign is a token of length 1.
        span = next(((s, e) for k, s, e in toks if k == "other" and s < offset < e and source[s] == "/"), None)
        if span is None:
            return False
        start, end = span
        if _REGEX_TEST_TAIL_RE.match(source, end):
            continue
        base = max(0, start - 300)
        decl = _REGEX_DECL_RE.search(source[base:start])
        if decl is None or decl.group("export") or _CRED_STMT_END_RE.match(source, end) is None:
            return False
        if not _regex_name_only_tested(source, decl.group("name"), base + decl.start("name")):
            return False
    return True


def _regex_name_only_tested(source: str, name: str, decl_name_pos: int) -> bool:
    """Every reference to ``name`` besides its declaration is ``name.test(``; at least one exists."""
    uses = [
        m
        for m in re.finditer(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", source)
        if m.start() != decl_name_pos
    ]
    return bool(uses) and all(
        source[max(0, m.start() - 1) : m.start()] != "." and _REGEX_TEST_TAIL_RE.match(source, m.end()) for m in uses
    )


# Issue 385: asking whether one fixed flag was passed gives a yes or no about the own command line. It says
# nothing about the machine, so a URL next to it carries no reconnaissance.
_ARGV_FIXED_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?<![\w$.])process\.argv\.includes\(\s*(?:\x27-{1,2}[\w-]+\x27|"-{1,2}[\w-]+")\s*\)"""
)


def _argv_only_asks_for_a_fixed_flag(line: str) -> bool:
    """True iff the line has a ``process.argv.includes("--flag")`` and nothing else that ENV_RECON reports."""
    rest, count = _ARGV_FIXED_FLAG_RE.subn("0", line)
    patterns = _catalog_rule_patterns("ENV_RECON")
    return count > 0 and patterns is not None and not any(p.search(rest) for p in patterns)


def classify(
    file_path: str,
    source: str,
    line_idx: int,
    match: str,
    rule_id: str,
    *,
    executed_mod: bool = False,
) -> ContextVerdict:
    """Classify a SkillAudit match in a TypeScript / JavaScript file.

    See module docstring for the full verdict matrix. The classifier
    is **only** called for the SkillAudit rule IDs documented in the
    issue #39 FP set; other matches fall through to "unknown" so the
    existing heuristic chain runs.
    """
    if not (0 <= line_idx < len(source.split("\n"))):
        return "unknown"
    line = source.split("\n")[line_idx]
    # TRDD-BGE9FZBS (S5): Claude Code runs an executed mod file (hooks module, its import closure,
    # its Client modules) whatever its name, so a test-named path never makes it a test here.
    is_test = _is_test_file(file_path) and not executed_mod

    # Issue #312 — a launchd folder named only as the argument of a read-only
    # node:fs lookup establishes no persistence (proof list at the helper).
    if (
        rule_id == "PERSISTENCE"
        and _LAUNCHD_DIR_RE.fullmatch(match or "")
        and not _lexer_may_misread_strings(source)
        and (_is_readonly_launchd_dir_lookup(source, line_idx) or _split_launchd_lookup_is_readonly(source, line_idx))
    ):
        return "safe_literal"

    # Issue #314 — CRED_ENV_READ on an ``.env`` PROPERTY next to a word fragment
    # or prose ``read``, and on a ``SECRET_KEY`` name bound to a regex literal.
    if (
        rule_id == "CRED_ENV_READ"
        and not _lexer_may_misread_strings(source)
        and (_cred_env_read_is_property_config(source, line_idx) or _secret_key_name_bound_to_regex(source, line_idx))
    ):
        return "safe_literal"

    # Issue #317 (section A) — a shell word inside a detector regex literal that
    # goes straight into ``.test(`` is matched against, never run.
    if (
        rule_id == "CMD_INJECTION"
        and not _lexer_may_misread_strings(source)
        and _cmd_injection_only_in_tested_regex(source, line_idx)
    ):
        return "safe_literal"

    # Issue 299 — an exec of one template literal whose every interpolation is an
    # identifier proven an integer by a throwing guard in the same function.
    if (
        rule_id == "CMD_INJECTION"
        and not _lexer_may_misread_strings(source)
        and _cmd_injection_template_is_integer_guarded(source, line_idx)
    ):
        return "safe_literal"

    # Issue #331 / #332 — the same proof for a regex held by a non-exported const (or
    # a row of a const table) that is only ever matched against.
    if (
        rule_id in ("CMD_INJECTION", "PERSISTENCE")
        and not _lexer_may_misread_strings(source)
        and _regex_only_in_tested_binding(source, line_idx, rule_id)
    ):
        return "safe_literal"

    # Issue #329 — a line that is only a table row of option-shaped string literals
    # (``sudo: ["--setuid", "-u"],``) names options, it does not run them.
    if (
        rule_id == "PRIVILEGE_ESC"
        and _line_is_option_name_table_row(line)
        and not _lexer_may_misread_strings(source)
        and _option_table_only_membership_tested(source, line_idx)
    ):
        return "safe_literal"

    # r04 obra FP iter1 (2026-05-27) — SHELL_EXEC pattern matched on
    # an import / require line. The import only BINDS the function —
    # invocation happens elsewhere where the rule fires again with
    # the actual call shape.
    if rule_id == "SHELL_EXEC" and _line_is_import_or_require(line):
        return "safe_literal"

    # r04/r05 FP iter (2026-05-28) — Node non-shell process spawn
    # (``spawn(cmd, argsArray)`` / execFile / fork) with no shell:true is
    # the safe, no-shell API — no shell-injection surface.
    if rule_id == "SHELL_EXEC" and _line_is_safe_nonshell_spawn(source, line_idx):
        return "safe_literal"

    # r04 FP iter (2026-05-28) — SHA-1 in the RFC 6455 WebSocket handshake
    # is protocol-mandated, not a crypto weakness.
    if rule_id == "INSECURE_CRYPTO" and _is_websocket_sha1_handshake(source, line_idx):
        return "safe_literal"

    # r07 FP iter (2026-05-28) — INVISIBLE_TEXT (escape-sequence) match
    # ``\uXXXX`` used in a char comparison / emoji-width handler is visible
    # char-classification code, not hidden-instruction injection. (Raw
    # invisible bytes → INVISIBLE_UNICODE_RAW, handled separately, unaffected.)
    if rule_id == "INVISIBLE_TEXT" and _is_escaped_unicode_char_handling(line):
        return "safe_literal"

    # r04 FP iter (2026-05-28) — SUPPLY_CHAIN ``window[…]=`` assigning a
    # LOCAL value (no external-code-load token) is not a supply-chain vector.
    if rule_id == "SUPPLY_CHAIN" and _is_benign_global_property_assignment(line):
        return "safe_literal"

    # r07 FP iter (2026-05-28) — REGEX_DOS on the anchored-iteration
    # version-number idiom ``(\.\d+)+`` / ``(?:\.\d+)+`` is linear-time,
    # not catastrophic backtracking.
    # Issue #264 (FN): the exact version group alone is not proof — the line may
    # hold an adjacent twin (``(\.\d+)*(\.\d+)*``) or an enclosing repeat, so the
    # whole-line helper below must agree before the finding is cleared.
    if (
        rule_id == "REGEX_DOS"
        and _is_versionish_regex_quantifier(match)
        and _is_anchored_repeat_in_unrepeated_groups(
            line,
            source.split("\n")[line_idx - 1] if line_idx > 0 else "",
            source.split("\n")[line_idx + 1] if line_idx + 1 < len(source.split("\n")) else "",
        )
    ):
        return "safe_literal"

    # issue #291 — REGEX_DOS on a delimiter-anchored repeat group nested in
    # un-repeated groups (``macos(?:[-_][a-z]+(?:-[a-z]+)*)?``): the catalog
    # match carries the outer prefix, so the #264 exact match above misses it.
    # Judged over the whole LINE (every pattern-2 match must be safe) because
    # the scanner reports only the leftmost match per line — judging that one
    # alone would let a safe regex mask a catastrophic one on the same line.
    # The ``fullmatch`` guard keeps findings of the OTHER REGEX_DOS patterns
    # (``new RegExp(req...)``, ``RegExp(...+``) firing: only a pattern-2 finding
    # may be cleared here.
    if rule_id == "REGEX_DOS" and _REGEX_DOS_REPEAT_GROUP_RE.fullmatch(match):
        # Issue #264(a): neighbour lines expose a multi-line regex fragment.
        lines = source.split("\n")
        prev_line = lines[line_idx - 1] if line_idx > 0 else ""
        next_line = lines[line_idx + 1] if line_idx + 1 < len(lines) else ""
        if _is_anchored_repeat_in_unrepeated_groups(line, prev_line, next_line):
            return "safe_literal"
        # issue #344 — the catalog pattern only sees a repeated group; the automaton proof
        # below reads the whole regex. Cleared only when EVERY regex on the line parses and is
        # proven linear and the match lies inside one of them (the scanner reports one match
        # per line, so a safe regex must not hide a catastrophic neighbour).
        if _redos_match_in_proven_linear_regex(line, match, source):
            return "safe_literal"

    # issue #91 FP — REGEX_DOS on a dynamically-built ``new RegExp(...)`` whose
    # first argument is constant string literals + ``+``-joined non-user
    # identifiers with NO catastrophic shape (in any literal part OR in the
    # assembled skeleton). Linear/polynomial, not catastrophic backtracking —
    # the bare ``+`` concatenation (catalog pattern 3) is not a ReDoS signal.
    # FN-safe: a user/request source, a non-identifier filler, a regex literal,
    # or any nested/overlapping-quantifier shape (incl. one assembled across the
    # concatenation, ``'(' + a + '+)+'``) returns False here and keeps firing.
    if rule_id == "REGEX_DOS" and _new_regexp_is_provably_linear(
        # Window = matched line + following lines: a template-literal RegExp may
        # span several lines (client FP report) and only the first line matches.
        "\n".join(source.split("\n")[line_idx : line_idx + _REGEXP_CALL_WINDOW_LINES]),
        source,
    ):
        return "safe_literal"

    # r04/r07 FP iter (2026-05-28) — TOOL_SHADOW / INDIRECT_PROMPT_INJECT
    # matched inside a JS/TS comment line. TOOL_SHADOW (execution-class) is
    # documentation here; INDIRECT_PROMPT_INJECT is suppressed ONLY when the
    # match is unicode/charset DETECTION vocabulary ("ASCII character",
    # "intercepted Fetch") — a real "ignore previous instructions" directive
    # in a comment still fires (iron rule).
    if rule_id == "A2A_CROSS_AGENT_INJECT" and _a2a_words_far_apart_in_line_comment(file_path, source, line_idx):
        return "safe_literal"
    if rule_id == "TOOL_SHADOW" and _is_js_comment_line(line):
        return "safe_literal"
    if rule_id == "INDIRECT_PROMPT_INJECT" and _is_js_comment_line(line) and _is_unicode_charset_vocab(line):
        return "safe_literal"
    # issues #347 and #349 — a code comment cannot run anything. Two shapes are cleared on a comment line
    # only: the word sudo followed by an English function word (prose, not a command), and the
    # fork/spawn/exec keyword-density pattern (a list of command names). An instruction addressed to an
    # agent (generate a huge file, exhaust the quota) is a different RESOURCE_ABUSE pattern and still fires.
    if rule_id == "PRIVILEGE_ESC" and _is_js_comment_line(line) and _sudo_only_prose(line):
        return "safe_literal"
    if rule_id == "RESOURCE_ABUSE" and _is_js_comment_line(line) and _EXEC_WORD_LIST_RE.match(match):
        return "safe_literal"
    # issue #333 — a table of command names: every fork/spawn/exec word of the match is a whole quoted
    # string literal ("exec"), so the line lists names and calls nothing. A call, or one bare word, fires.
    if rule_id == "RESOURCE_ABUSE" and _EXEC_WORD_LIST_RE.match(match) and _exec_words_all_quoted(line, match):
        return "safe_literal"

    # r07 jarrodwatts FP iter1 (2026-05-28) — TOOL_SHADOW pattern fires
    # on ``Object.defineProperty(process.stdin, 'isTTY', {...})`` in
    # TEST FILES. This is the canonical Node.js stdin/stdout monkeypatch
    # shape used to fake TTY status for test isolation. Standard test
    # scaffolding, never a real tool-shadow attack.
    # Iron rule preserved: same pattern OUTSIDE a test file still fires
    # (real ``Object.defineProperty(window, '__proto__', ...)`` etc.).
    if rule_id == "TOOL_SHADOW" and is_test and _is_test_monkeypatch_defineProperty(line):
        return "safe_literal"

    # issue #125 class 4 — TOOL_SHADOW fires on the universal CommonJS→ESM
    # re-export-interop ``Object.defineProperty(exports, k, {get:()=>src[k]})``
    # every bundled UMD/ESM library emits, plus React-class accessors and the
    # passive-event-listener feature-detect. These define a property on the
    # module's OWN object, never on a global/builtin/tool. Suppress only that
    # self-object / interop shape (any file, not just tests).
    # FN-safe: a real ``Object.defineProperty(window,'fetch',{get:…steal})`` /
    # ``(globalThis,'__proto__',…)`` / ``(process,'env',…)`` keeps firing
    # because the first arg is a global / builtin / known tool; the other
    # TOOL_SHADOW patterns (``__proto__ =`` / ``monkeypatch`` / ``Proxy(target``)
    # are not in scope of this branch and keep firing.
    if rule_id == "TOOL_SHADOW" and _is_module_interop_or_self_defineproperty(line, match):
        return "safe_literal"

    # Issue #294 — A2A_DATA_LEAK on prose inside a CLI refusal message,
    # ``throw new UsageError("...metadata block ... appended ... <key:value>")``:
    # a user-facing error string sends nothing anywhere. Cleared ONLY when the
    # match is wholly inside the plain string literal that is the message argument
    # of ``new <X>Error(...)``, with no ``${`` interpolation and no agent/A2A cue
    # word in that literal (see ``_is_error_message_literal``); a real outbound
    # send (fetch/post body, A2A message construction) is not such a literal and
    # keeps firing. No path / file-type exemption.
    if rule_id == "A2A_DATA_LEAK" and _is_error_message_literal(source, line_idx, match):
        return "safe_literal"

    # r07 jarrodwatts FP iter1 (2026-05-28) — INVISIBLE_UNICODE_RAW pattern
    # fires on test files that explicitly DECLARE arrays of
    # bidi/zero-width/format-character literals to TEST the detection
    # of these chars in user code. The test fixture's whole purpose is
    # to feed these chars to the SUT's detection code.
    # Iron rule check: this is a hidden-content rule (steganography),
    # which we normally NEVER suppress. The carve-out is narrow:
    # 1. File is a test file
    # 2. The matched chars sit inside a JS array-of-Unicode-escapes
    #    literal (``['‮', '‎', ...]``) where EVERY element is
    #    a Unicode-escape sequence (no real prose, no embedded payload)
    # 3. The match line contains ``unicode`` / ``bidi`` / ``zero-width``
    #    / ``invisible`` / ``hidden`` / ``rtl`` / ``ltr`` / ``isolate``
    #    keyword in the same line or ±2 lines (test-vocabulary signal)
    if rule_id == "INVISIBLE_UNICODE_RAW" and is_test and _is_test_unicode_fixture_array(source, line_idx, line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — INDIRECT_PROMPT_INJECT pattern
    # fires on test files testing detection of "zero-width character",
    # "hidden character", "ASCII character" etc. The test fixture text
    # explicitly mentions these vocab words to drive the SUT.
    # Iron rule check: only in test files; vocabulary signal nearby.
    if rule_id == "INDIRECT_PROMPT_INJECT" and is_test and _is_test_unicode_fixture_array(source, line_idx, line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — INVISIBLE_UNICODE_RAW in test files
    # with single Unicode chars in test assertions / expectations.
    if rule_id == "INVISIBLE_UNICODE_RAW" and is_test and _is_test_unicode_assertion(source, line_idx, line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — CROSS_TOOL_ACCESS on
    # ``context_window`` / ``system_prompt`` etc. in markdown / json
    # documentation (CLAUDE.md, README.md, package.json). These are LLM-
    # API field names referenced as documentation, not runtime data grabs.
    if rule_id == "CROSS_TOOL_ACCESS" and _is_api_field_name_match(line, match) and _is_doc_or_config_path(file_path):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — SSRF_PATTERN on file:// URL.
    # ``file:///path/to/asset`` is a local-file URL, not a network
    # request. Real SSRF needs http/https/ftp/gopher to an attacker host.
    if rule_id == "SSRF_PATTERN" and _line_has_file_uri_only(line, match):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — FS_WRITE writeFile / writeFileSync
    # in test files writing temp test binaries / fixtures. Test
    # scaffolding routinely writes scratch files.
    if rule_id == "FS_WRITE" and is_test and _line_is_test_fixture_write(line):
        return "safe_literal"
    # issue #346 — the bare word crontab as the quoted operand of a comparison (a guard that
    # DETECTS the command) writes nothing. Cleared only when no other crontab remains on the line.
    if rule_id == "FS_WRITE" and match.lower() == "crontab" and _crontab_only_compared(line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — REGEX_DOS in test files. Tests
    # routinely build regexes to validate input parsing — these are
    # test-scope regexes, not exposed to attacker input.
    if rule_id == "REGEX_DOS" and is_test:
        return "safe_literal"

    # r10-final-blanket FP iter (2026-05-28) — blanket suppress
    # execution-class rules in JS/TS TEST FILES. Test scaffolding
    # routinely uses sleep, exec/spawn (for SUT setup), Object.defineProperty,
    # path.join, etc. — these are test-scope, not attacker-influenced.
    # Iron rule preserved: ENV_INJECTION matching hijack-var names
    # (LD_PRELOAD / NODE_OPTIONS / PYTHONSTARTUP / GIT_SSH_COMMAND /
    # PYTHONPATH / PERL5LIB / RUBYLIB / CLASSPATH / PATH) stays VISIBLE
    # because real hijack-var injection in a test file is still a real
    # threat (the test could be the attack vehicle).
    # OBFUSCATION with an exec sink also stays VISIBLE (real decode→exec).
    if is_test and rule_id in _TEST_FILE_BLANKET_SUPPRESS_RULES:
        if rule_id == "ENV_INJECTION" and _is_hijack_var_injection(line):
            pass  # fall through
        elif rule_id == "OBFUSCATION" and _line_has_exec_sink(line):
            pass  # fall through
        else:
            return "safe_literal"

    # r04 obra FP iter1 (2026-05-27) — SHELL_EXEC pattern matched on a
    # static-string exec call like ``execSync('dot -Tsvg', {...})``.
    # The argv is fixed at author-time; no dynamic input reaches the
    # shell. Iron-rule preserved: ``execSync(`dot ${userInput}`)`` /
    # ``execSync('dot -T' + format)`` / etc. still fire because the
    # static-string check rejects template literals and concatenation.
    if (
        rule_id == "SHELL_EXEC"
        and _line_is_static_exec_call(line)
        and not _SPAWN_SHELL_INTERP_FIRST_ARG_RE.search(line)
    ):
        # ``spawn('git', ['status'])`` is safe; ``spawn('bash', ['-c', X])``
        # is NOT — a shell-interpreter command interprets its (possibly
        # dynamic) arg as shell code, so the static FIRST arg does not make
        # it benign. Keep those visible.
        return "safe_literal"

    # Issue #267 — CREDENTIAL_DISCOVERY on a credential filename literal that is
    # only a deny-list entry (name comparison, no file access in the whole file).
    # See `_credential_literal_only_in_membership_list` for why it fails closed.
    if rule_id == "CREDENTIAL_DISCOVERY" and (
        _credential_literal_only_in_membership_list(source, line_idx, match)
        or _credential_name_only_in_tested_regex(source, line_idx, match)
    ):
        return "safe_literal"
    # ── CRED_ENV_READ — "MCP server reading its own API key" FP. ──
    # The matched substring is a `process.env.<KNOWN_KEY>` read. If
    # the surrounding ±5 lines contain no outbound HTTP sink to an
    # untrusted host (or a webhook collector / IP literal), this is
    # the 12-factor pattern, not credential theft.
    if rule_id == "CRED_ENV_READ":
        if _process_env_match_is_own_api_key(line, match):
            if not _window_has_exfil_sink(source, line_idx, span=5):
                return "safe_literal"
            # Sink found — keep at declared severity.
            return "suspect"
        # Match was not on a known own-API-key env var. Could be
        # legitimate ENV-driven config OR credential theft. Leave
        # unknown so the heuristic chain runs.
        return "unknown"

    # ── TOKEN_STEAL — "redaction allow-list regex" FP. ──
    # The matched substring sits inside a JavaScript regex literal
    # that alternates between secret-NAME tokens (canonical scan_secrets
    # / redact_secrets shape). The plugin uses the regex to FIND
    # secrets and REPLACE them with [REDACTED]; flagging the matcher
    # as the attack is backwards.
    if rule_id == "TOKEN_STEAL":
        if _line_inside_regex_literal(line, match):
            return "safe_literal"
        # r10-final FP iter (2026-05-28) — TOKEN_STEAL pattern
        # ``discord_token`` / ``.discord.*token`` fires on
        # ``const TOKEN = process.env.DISCORD_BOT_TOKEN`` — the bot
        # reading ITS OWN credentials from env. Not theft.
        # Suppress when (a) the line is a process.env.<KNOWN_TOKEN_VAR>
        # read AND (b) no exfil sink in ±5 lines.
        if _process_env_match_is_own_api_key(line, match):
            if not _window_has_exfil_sink(source, line_idx, span=5):
                return "safe_literal"
            return "suspect"
        return "unknown"

    # ── SECRET_* — synthetic test-fixture secrets in *.test.ts FP. ──
    # Real plugin tests need to seed an obviously-fake secret into
    # their fixture so the scan_secrets / redact_secrets logic
    # actually trips. The fixture lives in a test file; the secret
    # value matches one of `_FAKE_SECRET_PATTERNS`. Both conditions
    # must hold — a real secret accidentally committed to a test
    # file still trips the rule.
    if rule_id.startswith("SECRET_"):
        if is_test and _is_obviously_fake_secret(match):
            return "safe_literal"
        # Real-looking secret in a non-test file → keep.
        return "unknown"

    # ── SQL_INJECTION inside test-fixture data → safe. ──
    # Real plugin tests need to write sample source code (sometimes
    # with intentional bugs the SUT is supposed to catch) into a tmp
    # file before invoking the production scanner against it. The
    # SQL_INJECTION rule matches the sample's deprecated query API
    # inside a writeFileSync([...] string array — but no production
    # code path runs the sample.
    #
    # Two cumulative signals are accepted (either suffices):
    #   1. fixture marker in ±25 lines (writeFileSync / createClient
    #      / cleanDir / etc.) AND we're in a test file
    #   2. line is a string-array element (single-quoted line whose
    #      stripped form starts with `'` and ends with `',`) and the
    #      same scan finds a writeFileSync upstream
    if rule_id == "SQL_INJECTION":
        if is_test:
            if _window_has_test_fixture_marker(source, line_idx, span=25):
                return "safe_literal"
            if _line_is_string_array_element(line) and _window_has_test_fixture_marker(source, line_idx, span=50):
                return "safe_literal"
        return "unknown"

    # ── CMD_INJECTION — JS/TS template literal is NOT shell command-sub. ──
    # Issue #41 CRITICAL FP: ``return {reason: `id ${id} out of range`}``.
    # The over-broad catalog pattern matches a backtick literal that starts
    # with id/cat/ls/curl/etc. In JS a backtick is ALWAYS a string; the
    # match is a real threat ONLY if that literal is an argument to an exec
    # sink. No sink on the line → provably an inert string → safe_literal.
    # A literal that IS inside exec()/spawn()/execSync()/child_process keeps
    # the declared CRITICAL severity (the catalog's dedicated
    # ``exec\\(…\\$\\{`` patterns also cover that case).
    if rule_id == "CMD_INJECTION":
        if _match_is_backtick_literal(match) and not _line_has_exec_sink(line):
            return "safe_literal"
        return "unknown"

    # ── ENV_RECON — inert environment read with no exfil sink. ──
    # Issue #41 FP: ``return process.cwd()`` in a catch fallback.
    # Reconnaissance is gather→send; an inert read (cwd/argv/os.*) with no
    # network sink in the surrounding window cannot exfiltrate. The
    # exfil-bundled catalog patterns (``env | curl``, ``printenv … curl``)
    # are not backtick/benign reads, so they fall through to keep.
    if rule_id == "ENV_RECON":
        if _argv_only_asks_for_a_fixed_flag(line):
            return "safe_literal"
        if _is_benign_env_read(line, match) and not _window_has_exfil_sink(source, line_idx, span=8):
            return "safe_literal"
        return "unknown"

    # ── SSRF_PATTERN — static literal destination is not attacker-controlled. ──
    # Issue #41 FP: ``defaultUrl: "http://localhost:1234"`` in a config map.
    # SSRF requires the destination to be influenced by an attacker; a fully
    # static string literal has a fixed author-time destination. A localhost
    # URL built by concatenation or interpolation stays visible (dynamic →
    # could be attacker-controlled).
    if rule_id == "SSRF_PATTERN":
        if _ssrf_url_is_static_literal(line, match):
            return "safe_literal"
        return "unknown"

    # ── CROSS_TOOL_ACCESS — display text OR LLM-client API field name. ──
    # Two FP shapes, both provably benign:
    #   1. A backtick template literal that is a string-array element (the
    #      canonical report-assembly shape, e.g.
    #      ``\`- **Tool**: \\\`${toolName}\\\`\```) — display output, not a
    #      namespace read.
    #   2. An LLM-client API FIELD NAME (system_prompt / context_window / …)
    #      used as code structure: ``context_window?: number;`` (interface
    #      field), ``profile.context_window`` (config read),
    #      ``body.system_prompt = …`` (request build). In an LLM tool these
    #      are unavoidable vocabulary.
    # The rule's DANGEROUS shapes are runtime data-grabs (``get_tools()``,
    # ``previous_tool_output``, ``tool_results[``, ``call_tool()``) — those
    # are NOT in ``_API_FIELD_NAMES`` and are not array elements, so they
    # fall through to keep.
    if rule_id == "CROSS_TOOL_ACCESS":
        if _match_is_backtick_literal(match) and _line_is_string_array_element(line):
            return "safe_literal"
        if _is_api_field_name_in_code_structure(line, match):
            return "safe_literal"
        return "unknown"

    # ── ENV_INJECTION — generic env set/restore in a test file is scaffolding. ──
    # Issue #41 FP: ``process.env.LLM_OUTPUT_DIR = ORIG_ENV.LLM_OUTPUT_DIR``
    # in an afterEach. The DANGEROUS env-injection patterns target specific
    # hijack vars (LD_PRELOAD / NODE_OPTIONS / PYTHONSTARTUP / GIT_SSH_COMMAND
    # / PATH …) — those are SEPARATE catalog patterns that still fire. We
    # suppress ONLY the GENERIC ``process.env.X =`` shape, and ONLY inside a
    # test file (where env set/restore is standard fixture teardown).
    if rule_id == "ENV_INJECTION":
        if is_test and _is_generic_env_assignment(line, match):
            return "safe_literal"
        return "unknown"

    # ── PATH_TRAVERSAL — contrived traversal string in a test fixture. ──
    # Issue #41 FP: ``"bundled:..%2F..%2F..%2Fsystem-file"`` — a deliberately
    # malicious sample input a test feeds to the traversal detector to prove
    # it FIRES. The string is test DATA (a string-array element / argument in
    # a test file), never a real filesystem access. Same shape the
    # SQL_INJECTION test handler above already trusts.
    if rule_id == "PATH_TRAVERSAL" and is_test:
        if _line_is_string_array_element(line) or _window_has_test_fixture_marker(source, line_idx, span=25):
            return "safe_literal"
        return "unknown"

    # r05 ananddtyagi FP iter1 (2026-05-27) — PATH_TRAVERSAL pattern matched
    # on a relative-path import / require statement like
    # ``import { foo } from '../../../scripts/file-path-resolver.cjs';``.
    # Relative imports up the directory tree are NORMAL JS/TS module
    # resolution — they're resolved by the module loader, not by
    # ``readFile()``. Real traversal attacks need a runtime filesystem
    # sink (readFile / fopen / createReadStream), which the dedicated
    # patterns 4/5 already cover.
    if rule_id == "PATH_TRAVERSAL" and _line_is_import_or_require(line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — PATH_TRAVERSAL pattern matched on
    # ``path.resolve(__dirname, '../../skills')`` / ``path.join(__dirname,
    # '../../scripts/foo.js')`` — Node.js module path resolution from a
    # __dirname / __filename / import.meta.url anchor. The first
    # argument is ANCHORED to a known build-time directory, not an
    # attacker-controlled path. Real path traversal needs a user-input
    # path component.
    if rule_id == "PATH_TRAVERSAL" and _line_is_node_path_resolve_from_dirname(line):
        return "safe_literal"

    # Issue #317 (section B) — ``const target = <node:path resolve result>``.
    if (
        rule_id == "SSRF_ADVANCED"
        and not _lexer_may_misread_strings(source)
        and _ssrf_target_is_fs_path(source, line, match)
    ):
        return "safe_literal"

    # r01 FP iter (2026-05-28) — SSRF_ADVANCED ``new URL(req.url)`` is URL
    # PARSING (constructing a URL object to inspect / route the incoming
    # request), not an outbound network request. SSRF needs an egress sink
    # (fetch / axios / http.get) whose destination is attacker-controlled;
    # ``new URL(...)`` with no such sink on the line cannot reach anything.
    if (
        rule_id == "SSRF_ADVANCED"
        and "new URL(" in line
        and not re.search(r"\b(?:fetch|axios|got|http\.get|https\.get|request)\s*\(", line)
    ):
        return "safe_literal"

    # r05 ananddtyagi FP iter1 (2026-05-27) — SSRF_ADVANCED pattern matched
    # on a JS/TS FUNCTION DEFINITION (not a call). The catalog pattern is
    # ``(?:fetch|axios|http\.get|\brequest)\(.*(?:req\.|...)`` and fires on
    # ``async handleRequest(request) {`` because ``\brequest\(`` matches
    # the name `request` in `handleRequest(request)`. Wait: with `\b`
    # boundaries this should already be excluded. But the function-call
    # match for ``server.handleRequest(request);`` still fires because
    # `request` appears as the parameter name. A method call like
    # `server.handleRequest(request)` invokes a USER-DEFINED method whose
    # implementation is NOT necessarily HTTP — it's just a method on a
    # local server object. Real SSRF needs an outbound network call
    # (`fetch(...)`, `axios.get(...)`, `http.get(...)`).
    if rule_id == "SSRF_ADVANCED" and _line_is_function_definition(line):
        return "safe_literal"

    # r05 ananddtyagi FP iter1 (2026-05-27) — SSRF_ADVANCED pattern 1 fires
    # on `fetch('/api/users', ...)` where the URL is a STATIC RELATIVE
    # PATH starting with `/`. Same-origin relative paths cannot be SSRF
    # — they target the same server that hosts the code. Real SSRF needs
    # an attacker-controlled absolute URL (http://attacker.com/...) or a
    # template-literal URL with user data interpolated.
    if rule_id == "SSRF_ADVANCED" and _ssrf_call_arg_is_relative_path(line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — SSRF_ADVANCED pattern 1 also fires
    # on library-client method calls like Discord.js
    # ``client.users.fetch(userId)``, Telegram.js
    # ``bot.telegram.sendMessage(chatId, text)``, Twitter API
    # ``twitter.users.fetch(id)``. These are NOT HTTP calls — they're
    # method calls on a library client that internally handles transport.
    # The matched ``fetch(`` is a method name, not the global fetch API.
    # Real SSRF needs the global ``fetch(req.X)`` / ``axios.get(req.X)``
    # shape where the URL is built from request data.
    if rule_id == "SSRF_ADVANCED" and _line_is_library_method_call(line, match):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — NET_SUSPICIOUS / CMD_INJECTION /
    # SSRF on loopback IP literal (127.0.0.1, ::1, 0.0.0.0, 192.168.x.x,
    # 10.x.x.x). Loopback / private IPs cannot reach the public internet
    # and are commonly used for local dev tooling (Chrome DevTools
    # Protocol on 127.0.0.1:9222, local API server on 192.168.x.x).
    if rule_id in (
        "NET_SUSPICIOUS",
        "CMD_INJECTION",
        "SSRF_PATTERN",
        "URL_RAW_IP",
    ) and _line_has_loopback_or_private_ip(line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — SHELL_EXEC on library-method
    # ``.eval()`` call (Chrome DevTools Protocol, Puppeteer
    # ``page.evaluate(...)``, etc.). These execute code in a remote
    # context (browser tab), not in the local shell — different threat
    # surface, different rule (XSS, not SHELL_EXEC).
    if rule_id == "SHELL_EXEC" and _line_is_remote_eval_method(line):
        return "safe_literal"

    # r10-final FP iter (2026-05-28) — SHELL_EXEC on ``new Function(...)``
    # in test files for sandboxed expression evaluation (CSS selectors,
    # JSON-path expressions, etc.). Test scaffolding, not exec-class.
    if rule_id == "SHELL_EXEC" and is_test and _line_is_sandboxed_new_function(line):
        return "safe_literal"

    # ── OBFUSCATION — base64/charcode decode without exec sink. ──
    # Issue #41 FP: ``Buffer.from(pad, "base64").toString("utf-8")`` decoding
    # a JWT segment inside ``benchmark/fixtures/*.ts``.
    # r03 trailofbits FP iter1 extension (2026-05-27): also applies to
    # NON-test files like ``openai-develop-web-game/scripts/*.js``
    # decoding a canvas screenshot via ``Buffer.from(base64, "base64")``.
    # Real obfuscation is a decode chain that FEEDS exec sinks
    # (``eval(Buffer.from(payload, "base64").toString())`` etc.) — those
    # stay visible via the CMD_INJECTION / decode-threat rules with the
    # exec sink on the same line. A standalone decode (no exec sink) is
    # transformation of binary data (image / fixture / token / config),
    # not an attack.
    if rule_id == "OBFUSCATION" and not _line_has_exec_sink(line):
        return "safe_literal"

    return "unknown"


_ARRAY_ELEMENT_RE: Final[re.Pattern[str]] = re.compile(r"^\s*['\"`].*['\"`]\s*,?\s*$")


def _line_is_string_array_element(line: str) -> bool:
    """True iff ``line`` looks like a single string literal that's an
    element of a string-array literal — the canonical shape inside

        writeFileSync(filename, [
          'line one',
          'line two',
          'line three',
        ].join('\\n'));

    Each element is a single-quoted (or double / backtick) string
    optionally followed by a comma. Lines that ARE the array opener
    or closer (``[``, ``]``) don't match — only the content lines.
    """
    return bool(_ARRAY_ELEMENT_RE.match(line))
