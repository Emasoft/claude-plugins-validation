r"""Issue #314 — CRED_ENV_READ on non-credential configuration and key matching.

Shapes from llm-externalizer v14.7.18 (public): governor/controller.ts lines 145
and 158 (the ``read`` inside ``threadsEnv`` / the word "read" in an error
message, next to an ``.env`` PROPERTY of a settings table) and
classifiers/l2/redact.ts line 9 (``const SECRET_KEY =`` bound to a regex that
recognises secret-shaped key names for redaction). The ``readonly`` shape of
estimate.ts:57 is covered by test_issue_314_cred_env_read_readonly.py.
Every control must keep firing at the catalog severity (critical).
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


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _cred(content: str) -> list[dict]:
    """Actionable (non-suppressed) CRED_ENV_READ findings for ``content``."""
    return [
        f
        for f in scan_content(content, "src/governor/controller.ts")
        if f.get("ruleId") == "CRED_ENV_READ" and not f.get("suppressed")
    ]


@pytest.mark.parametrize(
    "src",
    [
        "const threadsEnv = LOCAL_GOVERNOR_KEYS.server_threads.env;\n",
        "throw new GovernorConfigError(`OLD is no longer read: set ${LOCAL_GOVERNOR_KEYS.ram_limit_pct.env} instead`);\n",
        "const SECRET_KEY =\n  /passw(or)?d|pwd|secret|api[-_]?key|private[-_]?key|(^|[-_.])token$/i;\n",
        "export const SECRET_KEY = /secret|api[-_]?key/i;\n",
    ],
)
def test_config_property_and_key_regex_are_not_credential_reads(src: str) -> None:
    """A word fragment or prose next to an ``.env`` property, or a key-name regex, reads nothing."""
    assert not _cred(src), _cred(src)


@pytest.mark.parametrize(
    "src",
    [
        # a real read call on a path held in a property
        "const t = readFileSync(cfg.env);\n",
        # a camelCase read word
        "const t = doRead(cfg.env);\n",
        # the whole environment handed over (owner question of a2ecfca3 left open)
        "const t = threads(process.env);\n",
        # a dotfile name
        'const t = readFileSync(".env", "utf8");\n',
        # a read inside a template interpolation is code
        "const msg = `value ${read(cfg.env)}`;\n",
        # a dotfile-style name inside a string (the read is static text)
        'execSync("while read l; do echo $l; done < prod.env");\n',
        # an earlier regex holding a quote is lexed whole (issue 317); a real read after it still fires
        'const q = /["\x27]/;\nconst t = readFileSync(cfg.env);\n',
        # a hard-coded secret
        # (the secret-shaped value is assembled here so the test source holds no literal)
        'const SECRET_KEY = "' + "sk-" + "live-" + "1234567890" + '";\n',
        # a backtick in an earlier regex makes the lexer read a string as code
        'const q = /`/;\nconst s = "`; const threadsEnv = KEYS.server_threads.env; `";\nconst z = 1; // `\n',
        # a regex that is not the whole value
        "const SECRET_KEY = /x/.source + process.env.EXTRA;\n",
        # a let can be rebound to a secret
        "let SECRET_KEY = /secret/i;\n",
    ],
)
def test_credential_controls_still_fire(src: str) -> None:
    """Real or unproven credential reads stay critical."""
    hits = _cred(src)
    assert hits, f"must fire CRED_ENV_READ: {src!r}"
    assert all(f.get("severity") == "critical" for f in hits), hits
