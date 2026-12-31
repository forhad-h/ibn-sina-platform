"""Production readiness: the service refuses laptop settings in production, and check-config lists them."""

from __future__ import annotations

import json

import pytest
from conftest import memory_settings

from ibn_sina import readiness
from ibn_sina.cli import main
from ibn_sina.services import build_services


def levels(settings, env=None) -> dict[str, str]:
    return {f.setting: f.level for f in readiness.check(settings, env or {})}


def test_development_defaults_are_not_ready():
    found = levels(memory_settings())
    for setting in ("IBN_SINA_AUTH", "IBN_SINA_STORE", "IBN_SINA_BRIEFING_SIGNING_KEY"):
        assert found[setting] == "error"
    assert found["OTEL_EXPORTER_OTLP_ENDPOINT"] == "warning"
    dev_db = memory_settings(store="postgres")  # docker-compose.yml's password
    assert levels(dev_db)["IBN_SINA_DATABASE_URL"] == "error"


def _p12(path, password=b"org-pass", days=3650):
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Org signer")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=400))
            .not_valid_after(now + timedelta(days=days)).sign(key, hashes.SHA256()))
    path.write_bytes(pkcs12.serialize_key_and_certificates(b"k", key, cert, None,
                                                           serialization.BestAvailableEncryption(password)))
    return path


def test_a_production_configuration_passes(tmp_path):
    key = _p12(tmp_path / "org.p12")
    good = memory_settings(environment="production", store="postgres",
                           database_url="postgresql://sina:s3cret@db.internal:5432/sina", auth="oidc",
                           oidc_issuer="https://sso.example.org/realms/intel", oidc_audience="ibn-sina-api",
                           briefing_signing_key=str(key), briefing_signing_password="org-pass",
                           llm_provider="vllm", vllm_url="http://vllm:8000/v1")
    findings = readiness.check(good, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4318"})
    assert [f for f in findings if f.level == "error"] == []
    assert levels(good.model_copy(update={"oidc_issuer": "http://localhost:8080/realms/ibn-sina"}),
                  {})["IBN_SINA_OIDC_ISSUER"] == "error"
    assert levels(good.model_copy(update={"briefing_signing_key": str(tmp_path / "missing.p12")}),
                  {})["IBN_SINA_BRIEFING_SIGNING_KEY"] == "error"
    assert levels(good.model_copy(update={"injection_guard": False}), {})["IBN_SINA_INJECTION_GUARD"] == "error"
    assert levels(good.model_copy(update={"briefing_signing_password": "wrong"}),
                  {})["IBN_SINA_BRIEFING_SIGNING_KEY"] == "error"
    expired = good.model_copy(update={"briefing_signing_key": str(_p12(tmp_path / "old.p12", days=-1))})
    assert levels(expired, {})["IBN_SINA_BRIEFING_SIGNING_KEY"] == "error"
    soon = good.model_copy(update={"briefing_signing_key": str(_p12(tmp_path / "soon.p12", days=10))})
    assert levels(soon, {})["IBN_SINA_BRIEFING_SIGNING_KEY"] == "warning"
    assert levels(good.model_copy(update={"briefing_trust_roots": str(tmp_path / "none.pem")}),
                  {})["IBN_SINA_BRIEFING_TRUST_ROOTS"] == "error"
    assert levels(good, {})["IBN_SINA_BRIEFING_TIMESTAMP_URL"] == "warning"  # no trusted time on signatures
    stamped = good.model_copy(update={"briefing_timestamp_url": "https://tsa.example.org/tsr"})
    assert "IBN_SINA_BRIEFING_TIMESTAMP_URL" not in levels(stamped, {})
    assert levels(good.model_copy(update={"briefing_timestamp_url": "tsa.example.org"}),
                  {})["IBN_SINA_BRIEFING_TIMESTAMP_URL"] == "error"
    assert levels(good.model_copy(update={"llm_provider": "anthropic"}), {})["IBN_SINA_PII_REDACTION"] == "warning"


def test_production_refuses_to_start_with_errors():
    with pytest.raises(ValueError, match="not ready for production") as exc:
        build_services(memory_settings(environment="production"), pdf=False)
    assert "IBN_SINA_AUTH" in str(exc.value) and "IBN_SINA_STORE" in str(exc.value)
    build_services(memory_settings(), pdf=False).close()  # development still starts with the same settings


def test_check_config_command(monkeypatch, capsys, tmp_path):
    for k, v in {"IBN_SINA_STORE": "memory", "IBN_SINA_AUTH": "none"}.items():
        monkeypatch.setenv(k, v)
    assert main(["check-config"]) == 1
    out = capsys.readouterr().out
    assert "error: IBN_SINA_AUTH" in out and "for a production deployment" in out
    key = _p12(tmp_path / "k.p12")
    tokens = json.dumps([{"sha256": "a" * 64, "user": "svc"}])
    for k, v in {"IBN_SINA_STORE": "postgres", "IBN_SINA_DATABASE_URL": "postgresql://u:p@db:5432/x",
                 "IBN_SINA_AUTH": "token", "IBN_SINA_API_TOKENS": tokens,
                 "IBN_SINA_BRIEFING_SIGNING_KEY": str(key), "IBN_SINA_BRIEFING_SIGNING_PASSWORD": "org-pass"}.items():
        monkeypatch.setenv(k, v)
    assert main(["check-config"]) == 0
