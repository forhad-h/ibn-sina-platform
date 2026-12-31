"""Production readiness: settings that are fine on a laptop and wrong in a deployment.

With ``IBN_SINA_ENVIRONMENT=production`` the service refuses to start while any *error* below holds, and logs the
*warnings*. ``ibn-sina check-config`` prints the same list for any environment, so a deployment can be checked
before it goes live.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Finding:
    level: str  # "error" | "warning"
    setting: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.setting}: {self.message}"


_DEV_DB = re.compile(r"://ibnsina:ibnsina@")


def check(settings, env: dict | None = None) -> list[Finding]:
    env = os.environ if env is None else env
    out: list[Finding] = []

    def err(setting, message):
        out.append(Finding("error", setting, message))

    def warn(setting, message):
        out.append(Finding("warning", setting, message))

    if settings.auth == "none":
        err("IBN_SINA_AUTH", "no sign-in: everyone is an unrestricted admin who sees every classification")
    if settings.store == "memory":
        err("IBN_SINA_STORE", "the in-memory store loses everything on restart; use postgres")
    elif _DEV_DB.search(settings.database_url):
        err("IBN_SINA_DATABASE_URL", "uses the development password from docker-compose.yml")
    if not settings.briefing_signing_key:
        err("IBN_SINA_BRIEFING_SIGNING_KEY", "briefings are signed with a self-signed development key; set your "
            "organisation's PKCS#12 certificate")
    elif not Path(settings.briefing_signing_key).is_file():
        err("IBN_SINA_BRIEFING_SIGNING_KEY", f"{settings.briefing_signing_key} does not exist")
    else:
        _check_signing_key(settings, err, warn)
    if settings.briefing_trust_roots and not Path(settings.briefing_trust_roots).is_file():
        err("IBN_SINA_BRIEFING_TRUST_ROOTS", f"{settings.briefing_trust_roots} does not exist")
    if settings.briefing_sign and not settings.briefing_timestamp_url:
        warn("IBN_SINA_BRIEFING_TIMESTAMP_URL", "briefing signatures carry no trusted time, so they read as "
             "untrusted once the signing certificate expires; set a time-stamping authority (RFC 3161)")
    elif settings.briefing_timestamp_url and not settings.briefing_timestamp_url.startswith(("http://", "https://")):
        err("IBN_SINA_BRIEFING_TIMESTAMP_URL", "must be the http(s) URL of an RFC 3161 time-stamping authority")
    if not settings.injection_guard:
        err("IBN_SINA_INJECTION_GUARD", "the prompt-injection screen of retrieved text is off")
    if settings.auth == "oidc":
        local = re.match(r"https?://(localhost|127\.)", settings.oidc_issuer or "")
        if local:
            err("IBN_SINA_OIDC_ISSUER", "points at localhost (the development Keycloak)")
        elif settings.oidc_issuer.startswith("http://"):
            warn("IBN_SINA_OIDC_ISSUER", "the issuer is plain http; tokens and logins should travel over TLS")
    if settings.auth == "token":
        warn("IBN_SINA_AUTH", "static API tokens: fine for services, but people should sign in with OIDC")
    if settings.llm_provider == "anthropic" and settings.pii_redaction == "off":
        warn("IBN_SINA_PII_REDACTION", "text sent to the Anthropic API is not redacted; consider 'external'")
    if settings.llm_provider == "extractive":
        warn("IBN_SINA_LLM_PROVIDER", "answers are extractive (no model); set anthropic or vllm for written answers")
    if settings.safety_model == "off":
        warn("IBN_SINA_SAFETY_MODEL", "no model-based safety check of requests and answers (rule-based guards only)")
    elif settings.safety_fail == "open":
        warn("IBN_SINA_SAFETY_FAIL", "requests go through unchecked when the safety classifier is down")
    if not (env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip():
        warn("OTEL_EXPORTER_OTLP_ENDPOINT", "no telemetry is exported")
    if settings.air_gap:
        from ibn_sina.security import guards

        for p in guards.check_settings(settings):
            err("IBN_SINA_AIR_GAP", p)
    return out


def enforce(settings) -> list[Finding]:
    """Raise if production settings have errors; return the warnings."""
    findings = check(settings)
    errors = [f for f in findings if f.level == "error"]
    if settings.environment == "production" and errors:
        raise ValueError("not ready for production:\n  " + "\n  ".join(str(f) for f in errors))
    return [f for f in findings if f.level == "warning"]


def _check_signing_key(settings, err, warn) -> None:
    """The organisation's PKCS#12 opens with the configured password and its certificate is in date."""
    from datetime import UTC, datetime, timedelta

    from ibn_sina.briefing.signing import BriefingSigner

    signer = BriefingSigner(settings.briefing_signing_key, settings.briefing_signing_password or None,
                            settings.data_dir)
    try:
        cert = signer._load().signing_cert
    except Exception:  # noqa: BLE001 - wrong password, not a PKCS#12, unsupported key
        err("IBN_SINA_BRIEFING_SIGNING_KEY", "could not be opened as a PKCS#12 bundle with "
            "IBN_SINA_BRIEFING_SIGNING_PASSWORD")
        return
    now = datetime.now(UTC)
    if now > cert.not_valid_after:
        err("IBN_SINA_BRIEFING_SIGNING_KEY", f"the signing certificate expired on {cert.not_valid_after:%Y-%m-%d}")
    elif now < cert.not_valid_before:
        err("IBN_SINA_BRIEFING_SIGNING_KEY", f"the signing certificate is not valid until "
            f"{cert.not_valid_before:%Y-%m-%d}")
    elif cert.not_valid_after - now < timedelta(days=30):
        warn("IBN_SINA_BRIEFING_SIGNING_KEY", f"the signing certificate expires on {cert.not_valid_after:%Y-%m-%d}; "
             "renew it (briefings signed with the old one keep verifying if the new one comes from the same CA)")
