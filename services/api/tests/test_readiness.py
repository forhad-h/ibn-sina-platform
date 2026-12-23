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


def test_a_production_configuration_passes(tmp_path):
    key = tmp_path / "org.p12"
    key.write_bytes(b"pkcs12")
    good = memory_settings(environment="production", store="postgres",
                           database_url="postgresql://sina:s3cret@db.internal:5432/sina", auth="oidc",
                           oidc_issuer="https://sso.example.org/realms/intel", oidc_audience="ibn-sina-api",
                           briefing_signing_key=str(key), llm_provider="vllm", vllm_url="http://vllm:8000/v1")
    findings = readiness.check(good, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4318"})
    assert [f for f in findings if f.level == "error"] == []
    assert levels(good.model_copy(update={"oidc_issuer": "http://localhost:8080/realms/ibn-sina"}),
                  {})["IBN_SINA_OIDC_ISSUER"] == "error"
    assert levels(good.model_copy(update={"briefing_signing_key": str(tmp_path / "missing.p12")}),
                  {})["IBN_SINA_BRIEFING_SIGNING_KEY"] == "error"
    assert levels(good.model_copy(update={"injection_guard": False}), {})["IBN_SINA_INJECTION_GUARD"] == "error"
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
    key = tmp_path / "k.p12"
    key.write_bytes(b"x")
    tokens = json.dumps([{"sha256": "a" * 64, "user": "svc"}])
    for k, v in {"IBN_SINA_STORE": "postgres", "IBN_SINA_DATABASE_URL": "postgresql://u:p@db:5432/x",
                 "IBN_SINA_AUTH": "token", "IBN_SINA_API_TOKENS": tokens,
                 "IBN_SINA_BRIEFING_SIGNING_KEY": str(key)}.items():
        monkeypatch.setenv(k, v)
    assert main(["check-config"]) == 0
