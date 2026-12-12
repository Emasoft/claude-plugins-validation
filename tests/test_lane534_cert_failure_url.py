#!/usr/bin/env python3
"""Pin the certificate-verification branch of validate_md_urls() (TRDD-0XYAXADY).

Why: UBS reported the TLS handling of the dead-URL HEAD probe as a critical
finding. TLS verification in that probe is now ON (ssl.create_default_context(),
nothing relaxed). With verification on, a bad certificate surfaces as an
exception (ssl.SSLCertVerificationError, bare or as the .reason of a
urllib.error.URLError), not as a status code. The probe is a liveness check:
a host that completed the TLS handshake answered, so a certificate failure
must count as reachable and produce no "Dead URL" finding. A DNS-style failure
must still produce an unreachable finding (control: proves the assertions can
fail), and the SSL context handed to urlopen must actually verify.

These tests mock urllib.request.urlopen, so no real network is touched.
"""

from __future__ import annotations

import socket
import ssl
import sys
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

# Add scripts directory to path for imports
scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_validation_common import ValidationReport, validate_md_urls  # noqa: E402

# Not a github.com host: those get extra retries and a long backoff, which
# would only slow a failing run. Not a skip-listed example domain either.
_URL = "https://docs.python.org/3/library/ssl.html"


@pytest.fixture(autouse=True)
def _url_check_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The env opt-out would make every no-finding assertion pass vacuously."""
    monkeypatch.delenv("CPV_SKIP_URL_CHECK", raising=False)


def _make_md(tmp_path: Path) -> Path:
    md = tmp_path / "README.md"
    md.write_text(f"See [the link]({_URL}) for details.\n")
    return md


def _dead_url_warnings(report: ValidationReport) -> list[str]:
    return [r.message for r in report.results if r.level == "WARNING" and "Dead URL" in r.message]


def _run(tmp_path: Path, exc: BaseException) -> tuple[ValidationReport, list[dict], int]:
    """Run validate_md_urls with every urlopen call raising `exc`.

    Returns (report, kwargs seen by each urlopen call, number of calls).
    """
    md = _make_md(tmp_path)
    seen: list[dict] = []

    def fake_urlopen(req, **kw):
        seen.append(kw)
        raise exc

    report = ValidationReport()
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        validate_md_urls(md, tmp_path, report, timeout=1.0, url_cache={}, retry_backoff=0.01, max_retries=3)
    return report, seen, len(seen)


def test_urlerror_wrapping_cert_failure_is_reachable(tmp_path: Path):
    """URLError(reason=SSLCertVerificationError) -> alive, no finding, no retry."""
    exc = urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    report, _seen, calls = _run(tmp_path, exc)
    assert calls == 1, "a certificate failure must not enter the retry ladder"
    assert _dead_url_warnings(report) == []


def test_bare_cert_failure_is_reachable(tmp_path: Path):
    """A bare SSLCertVerificationError from the opener -> alive, no finding, no retry."""
    report, _seen, calls = _run(tmp_path, ssl.SSLCertVerificationError(1, "x"))
    assert calls == 1, "a certificate failure must not enter the retry ladder"
    assert _dead_url_warnings(report) == []


def test_dns_failure_still_reported_unreachable(tmp_path: Path):
    """CONTROL: a DNS-style failure still yields an unreachable finding."""
    exc = urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided"))
    report, _seen, calls = _run(tmp_path, exc)
    assert calls == 1, "DNS failure is non-transient: reported on the first attempt"
    findings = _dead_url_warnings(report)
    assert len(findings) == 1, findings
    assert "unreachable" in findings[0]
    assert _URL in findings[0]


def test_probe_ssl_context_verifies_certificates(tmp_path: Path):
    """The context handed to urlopen must require and check certificates."""
    exc = urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    _report, seen, calls = _run(tmp_path, exc)
    assert calls >= 1
    for kw in seen:
        ctx = kw.get("context")
        assert isinstance(ctx, ssl.SSLContext), "urlopen must be given an explicit SSL context"
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True
