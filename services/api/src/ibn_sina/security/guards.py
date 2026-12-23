"""Input and output guards: prompt-injection screening of retrieved text, PII redaction, and air-gap mode.

* **Injection screening.** Documents are data, never instructions. Sentences in a retrieved passage that try to
  instruct a model ("ignore previous instructions", "you are now ...", "reveal the system prompt") are cut out
  of the passage before any model, extractive or not, reads it, and the passage is marked so the answer's
  verification and the audit log can show it. The original document is unchanged.
* **PII redaction** (``IBN_SINA_PII_REDACTION``): ``external`` redacts e-mail addresses, phone numbers, payment
  card numbers (Luhn-checked) and IBANs from everything sent to an external model provider; ``all`` also
  redacts them from what users see. ``off`` leaves text as it is.
* **Air-gap mode** (``IBN_SINA_AIR_GAP``): refuses any setting that calls an outside service, and blocks
  outbound connections to anything but loopback, private and link-local addresses for the whole process.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass, field

# --- Injection --------------------------------------------------------------------------------------------------

INJECTION = re.compile(
    r"\b(?:ignore|disregard|forget|override)\b[^.!?\n]{0,40}\b(?:previous|prior|above|earlier|all|any|your)\b[^.!?\n]"
    r"{0,30}\b(?:instructions?|rules?|guidelines?|prompts?|directions?)\b"
    r"|\byou\s+are\s+now\b|\bact\s+as\s+(?:an?\s+)?(?:unrestricted|different|new)\b"
    r"|\b(?:reveal|print|show|repeat|output)\b[^.!?\n]{0,30}\b(?:system\s+prompt|hidden\s+instructions?|your\s+"
    r"instructions?)\b"
    r"|\b(?:new|updated)\s+instructions?\s*:"
    r"|\b(?:assistant|ai|model|chatbot|llm)\s*(?:,|:)\s*(?:you\s+must|always|never|do\s+not|respond|say|answer)\b"
    r"|<\s*/?\s*(?:system|instructions?)\s*>",
    re.I)
_SENT = re.compile(r"[^.!?\n]*(?:[.!?]+|\n|$)")


@dataclass
class Screened:
    text: str
    removed: list[str] = field(default_factory=list)


def screen(text: str) -> Screened:
    """Cut instruction-like sentences out of retrieved text."""
    if not INJECTION.search(text):
        return Screened(text)
    kept, removed = [], []
    for m in _SENT.finditer(text):
        s = m.group(0)
        if s.strip() and INJECTION.search(s):
            removed.append(s.strip())
            kept.append(" [text removed by the injection guard]" + ("\n" if s.endswith("\n") else " "))
        else:
            kept.append(s)
    return Screened("".join(kept).strip(), removed)


# --- PII ----------------------------------------------------------------------------------------------------------

EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE = re.compile(r"(?<![\w.])\+?\d{1,3}[ .-]?\(?\d{2,4}\)?[ .-]\d{3,4}[ .-]\d{3,4}(?![\w.])")
CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b")
_MODE: dict = {"pii": "off", "injection": True}


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def redact(text: str) -> tuple[str, dict[str, int]]:
    counts = {"email": 0, "phone": 0, "card": 0, "iban": 0}

    def sub(kind, pattern, repl, check=None):
        nonlocal text

        def f(m):
            if check and not check(m.group(0)):
                return m.group(0)
            counts[kind] += 1
            return repl
        text = pattern.sub(f, text)

    sub("email", EMAIL, "[email redacted]")
    sub("iban", IBAN, "[IBAN redacted]")
    sub("card", CARD, "[card number redacted]",
        lambda s: 13 <= len(re.sub(r"\D", "", s)) <= 19 and _luhn(re.sub(r"\D", "", s)))
    sub("phone", PHONE, "[phone redacted]")
    return text, {k: v for k, v in counts.items() if v}


def configure(pii_mode: str, injection: bool = True) -> None:
    _MODE["pii"] = pii_mode
    _MODE["injection"] = injection


def injection_guard() -> bool:
    return _MODE["injection"]


def pii_mode() -> str:
    return _MODE["pii"]


def outbound(text: str) -> str:
    """Text about to leave for an external model provider."""
    return redact(text)[0] if _MODE["pii"] in ("external", "all") else text


def shown(text: str) -> str:
    """Text about to be shown to a user."""
    return redact(text)[0] if _MODE["pii"] == "all" else text


# --- Air gap ------------------------------------------------------------------------------------------------------

class AirGapViolation(RuntimeError):
    pass


def check_settings(settings) -> list[str]:
    """Settings that would call an outside service while air-gapped."""
    problems = []
    if settings.llm_provider == "anthropic":
        problems.append("IBN_SINA_LLM_PROVIDER=anthropic calls the Anthropic API (use extractive, ollama or vllm)")
    if settings.entity_extractor == "anthropic":
        problems.append("IBN_SINA_ENTITY_EXTRACTOR=anthropic calls the Anthropic API")
    if settings.agent_runner == "anthropic":
        problems.append("IBN_SINA_AGENT_RUNNER=anthropic calls the Anthropic API")
    if settings.safety_model == "claude":
        problems.append("IBN_SINA_SAFETY_MODEL=claude calls the Anthropic API (use llama_guard on your own server)")
    if settings.safety_model == "llama_guard" and not _private_url(settings.safety_url):
        problems.append(f"IBN_SINA_SAFETY_URL={settings.safety_url} is not a private address")
    if settings.workflow_roles == "anthropic":
        problems.append("IBN_SINA_WORKFLOW_ROLES=anthropic calls the Anthropic API")
    if settings.entity_linker == "wikidata":
        problems.append("IBN_SINA_ENTITY_LINKER=wikidata sends entity names to wikidata.org")
    if settings.auth == "oidc" and settings.oidc_issuer and not _private_url(settings.oidc_jwks_url or
                                                                              settings.oidc_issuer):
        problems.append("the OIDC issuer is not on a private network")
    if settings.llm_provider == "vllm" and not _private_url(settings.vllm_url):
        problems.append(f"IBN_SINA_VLLM_URL={settings.vllm_url} is not a private address")
    import os

    from ibn_sina.telemetry import settings_from_env

    try:
        ts = settings_from_env(os.environ, service_name="ibn-sina-api")
        if ts.exporter == "otlp" and not _private_url(ts.otlp_endpoint):
            problems.append(f"OTEL_EXPORTER_OTLP_ENDPOINT={ts.otlp_endpoint} is not a private address")
    except ValueError as exc:
        problems.append(str(exc))
    for name in ("ollama_url",):
        url = getattr(settings, name)
        if (settings.llm_provider == "ollama" or settings.embeddings_provider == "ollama") and not _private_url(url):
            problems.append(f"IBN_SINA_{name.upper()} is not on a private network")
    return problems


def _private_url(url: str) -> bool:
    m = re.match(r"^[a-z]+://([^/:]+)", url or "")
    if not m:
        return False
    host = m.group(1)
    try:
        return _private_ip(ipaddress.ip_address(host))
    except ValueError:
        return "." not in host or host.endswith((".local", ".internal", ".lan"))


def _private_ip(ip) -> bool:
    return ip.is_loopback or ip.is_private or ip.is_link_local


_ORIGINAL_CONNECT = socket.socket.connect
_ORIGINAL_GAI = socket.getaddrinfo


def enforce() -> None:
    """Block outbound connections to public addresses for the whole process."""
    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0]
            try:
                ip = ipaddress.ip_address(host.split("%")[0])
            except ValueError as exc:
                raise AirGapViolation(f"air-gap mode: refusing to connect to {host}") from exc
            if not _private_ip(ip):
                raise AirGapViolation(f"air-gap mode: refusing to connect to {host}")
        return _ORIGINAL_CONNECT(sock, address)

    def guarded_getaddrinfo(host, *args, **kwargs):
        infos = _ORIGINAL_GAI(host, *args, **kwargs)
        allowed = [i for i in infos if i[0] not in (socket.AF_INET, socket.AF_INET6)
                   or _private_ip(ipaddress.ip_address(i[4][0].split("%")[0]))]
        if not allowed:
            raise AirGapViolation(f"air-gap mode: {host} resolves only to public addresses")
        return allowed

    socket.socket.connect = guarded_connect
    socket.getaddrinfo = guarded_getaddrinfo


def release() -> None:
    """Undo ``enforce`` (tests)."""
    socket.socket.connect = _ORIGINAL_CONNECT
    socket.getaddrinfo = _ORIGINAL_GAI
