"""Observability: bayt-al-hikma's telemetry contract, spans and metrics for the paths that matter, nothing
classified in them, and a real OTLP/HTTP export."""

from __future__ import annotations

import gzip
import http.server
import json
import logging
import threading

import pytest
from conftest import ingest_samples, memory_settings
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ibn_sina import telemetry
from ibn_sina.main import create_app
from ibn_sina.security import guards
from ibn_sina.services import build_services

QUESTION = "What is the minimum AIS reporting interval for vessels under way?"


def test_settings_follow_the_shared_contract():
    s = telemetry.settings_from_env({}, service_name="ibn-sina-api", service_version="1.0")
    assert s.exporter == "none" and s.otlp_endpoint == "http://localhost:4318" and s.metric_interval_ms == 15000
    s = telemetry.settings_from_env({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/",
                                     "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=staging,team=a%2Cb",
                                     "OTEL_SERVICE_NAME": "sina"}, service_name="ibn-sina-api")
    assert s.exporter == "otlp" and s.otlp_endpoint == "http://collector:4318" and s.service_name == "sina"
    attrs = telemetry.resource_attributes(s)
    assert attrs["service.namespace"] == "ibn-sina" and attrs["deployment.environment.name"] == "staging"
    assert attrs["deployment.environment"] == "staging" and attrs["team"] == "a,b"
    assert telemetry.settings_from_env({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_SDK_DISABLED": "true"},
                                       service_name="x").exporter == "none"
    with pytest.raises(telemetry.TelemetryConfigError):
        telemetry.settings_from_env({"OTEL_TRACES_EXPORTER": "jaeger"}, service_name="x")
    with pytest.raises(telemetry.TelemetryConfigError):
        telemetry.settings_from_env({"OTEL_METRIC_EXPORT_INTERVAL": "200"}, service_name="x")


@pytest.fixture(scope="module")
def traced():
    spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
    telemetry.start_telemetry(telemetry.settings_from_env({}, service_name="ibn-sina-api"), span_exporter=spans,
                              metric_reader=reader)
    svc = build_services(memory_settings(), pdf=False)
    ingest_samples(svc)
    with TestClient(create_app(services=svc)) as c:
        yield c, spans, reader
    svc.close()
    telemetry.stop_telemetry()


def _metrics(reader) -> dict[str, list]:
    out: dict[str, list] = {}
    for rm in reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out.setdefault(m.name, []).extend(m.data.data_points)
    return out


def test_requests_answers_and_tools_are_traced_without_content(traced):
    c, spans, reader = traced
    spans.clear()
    cid = c.post("/api/chat", json={"question": QUESTION}).json()["conversation_id"]
    c.post("/api/agent", json={"question": "Who owns the Kestrel Dawn?"})
    c.get(f"/api/conversations/{cid}/messages")
    names = [s.name for s in spans.get_finished_spans()]
    assert "POST /api/chat" in names and "rag.ask" in names and "rag.retrieve" in names
    assert any(n.startswith("chat ") for n in names) and "agent.run" in names
    assert any(n.startswith("execute_tool ") for n in names)
    assert "GET /api/conversations/{conversation_id}/messages" in names  # the route, never the id
    by = {s.name: s for s in spans.get_finished_spans()}
    rag = by["rag.ask"]
    assert rag.parent is not None and rag.parent.span_id == by["POST /api/chat"].context.span_id
    assert rag.attributes["ibn_sina.answer.grounded"] is True and rag.attributes["ibn_sina.question.chars"] > 10
    assert by["POST /api/chat"].resource.attributes["service.namespace"] == "ibn-sina"
    # Nothing classified leaves in telemetry: no question text, answer text, names or ids in any attribute.
    blob = json.dumps([dict(s.attributes) for s in spans.get_finished_spans()] +
                      [[e.name, dict(e.attributes)] for s in spans.get_finished_spans() for e in s.events], default=str)
    for secret in ("Kestrel", "reporting interval", cid, "Varrow"):
        assert secret not in blob
    m = _metrics(reader)
    routes = {p.attributes["http.route"] for p in m["http.server.request.duration"]}
    assert "/api/chat" in routes and not any(cid in r for r in routes)
    tools = {p.attributes["gen_ai.tool.name"] for p in m["ibn_sina.agent.tool_calls"]}
    assert tools and all(t in {"search_documents", "find_entities", "entity_profile", "entity_connection",
                               "track_positions", "find_anomalies", "fleet_positions"} for t in tools)
    assert {p.attributes["ibn_sina.surface"] for p in m["ibn_sina.answers"]} >= {"chat", "agent"}


def test_briefing_spans(traced):
    c, spans, _ = traced
    spans.clear()
    assert c.post("/api/briefings", json={"request": "Brief me on GNSS spoofing in the strait"}).status_code < 300
    names = [s.name for s in spans.get_finished_spans()]
    assert "briefing.generate" in names


def test_refusals_are_counted(tmp_path):
    from ibn_sina.security.auth import token_hash

    reader = InMemoryMetricReader()
    telemetry.start_telemetry(telemetry.settings_from_env({}, service_name="t"), span_exporter=InMemorySpanExporter(),
                              metric_reader=reader)
    tokens = json.dumps([{"sha256": token_hash("v"), "user": "vic", "roles": ["viewer"]}])
    svc = build_services(memory_settings(auth="token", api_tokens=tokens), pdf=False)
    try:
        with TestClient(create_app(services=svc)) as c:
            assert c.get("/api/documents").status_code == 401
            r = c.post("/api/agent", json={"question": "x"}, headers={"Authorization": "Bearer v"})
            assert r.status_code == 403
        codes = sorted(p.attributes["http.response.status_code"] for p in _metrics(reader)["ibn_sina.auth.denied"])
        assert codes == [401, 403]
    finally:
        svc.close()
        telemetry.stop_telemetry()


def test_air_gap_needs_a_private_collector(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otlp.example.com")
    assert any("OTEL_EXPORTER_OTLP_ENDPOINT" in p for p in guards.check_settings(memory_settings()))
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4318")
    assert guards.check_settings(memory_settings()) == []


def test_spans_and_metrics_reach_an_otlp_http_receiver():
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    got: dict[str, list] = {"/v1/traces": [], "/v1/metrics": [], "/v1/logs": []}
    kinds = {"/v1/traces": ExportTraceServiceRequest, "/v1/metrics": ExportMetricsServiceRequest,
             "/v1/logs": ExportLogsServiceRequest}

    class Receiver(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            msg = kinds[self.path]()
            msg.ParseFromString(body)
            got[self.path].append(msg)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        run = telemetry.start_telemetry(telemetry.settings_from_env(
            {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_port}"}, service_name="ibn-sina-api"))
        with telemetry.span("rag.ask", **{"ibn_sina.question.chars": 12}):
            logging.getLogger("ibn_sina.test").warning("entity linking failed for %s", "Kestrel Dawn")
        telemetry.count("ibn_sina.answers", "Answers given", {"ibn_sina.surface": "chat"})
        run.force_flush()
        spans = [s for r in got["/v1/traces"] for rs in r.resource_spans for ss in rs.scope_spans for s in ss.spans]
        assert [s.name for s in spans] == ["rag.ask"]
        res = {a.key: a.value.string_value for a in got["/v1/traces"][0].resource_spans[0].resource.attributes}
        assert res["service.name"] == "ibn-sina-api" and res["service.namespace"] == "ibn-sina"
        names = {m.name for r in got["/v1/metrics"] for rm in r.resource_metrics for sm in rm.scope_metrics
                 for m in sm.metrics}
        assert "ibn_sina.answers" in names
        logs = [lr for r in got["/v1/logs"] for rl in r.resource_logs for sl in rl.scope_logs for lr in sl.log_records]
        assert [lr.body.string_value for lr in logs] == ["entity linking failed for %s"]
        assert logs[0].trace_id == spans[0].trace_id and logs[0].severity_text == "WARN"
        assert "Kestrel" not in str(got["/v1/logs"])
    finally:
        telemetry.stop_telemetry()
        srv.shutdown()


def test_logs_carry_templates_never_values():
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter as Spans

    try:
        from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
    except ImportError:
        from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
    logs = InMemoryLogRecordExporter()
    telemetry.start_telemetry(telemetry.settings_from_env({}, service_name="t"), span_exporter=Spans(),
                              log_exporter=logs)
    try:
        log = logging.getLogger("ibn_sina.workflows")
        log.info("generated %d scheduled briefing(s)", 3)
        try:
            raise ValueError("dark vessel Kestrel Dawn near the cutter")
        except ValueError:
            log.exception("workflow %s failed", "3f2a-conversation-id")
        log.warning(RuntimeError("the Varrow spoofing case"))  # not a template: only its type goes out
        logging.getLogger("httpx").warning("GET https://example.org/?q=Kestrel")  # not one of ours: not exported
        logging.getLogger("ibn_sina.x").debug("below INFO %s", "x")
        records = [d.log_record for d in logs.get_finished_logs()]
        bodies = [r.body for r in records]
        assert bodies == ["generated %d scheduled briefing(s)", "workflow %s failed", "<RuntimeError>"]
        failed = records[1]
        assert failed.attributes["exception.type"] == "ValueError" and failed.attributes["log.logger"] == \
            "ibn_sina.workflows" and failed.severity_text == "ERROR"
        dump = str([(r.body, dict(r.attributes)) for r in records])
        for leak in ("Kestrel", "Varrow", "3f2a-conversation-id", "dark vessel"):
            assert leak not in dump
    finally:
        telemetry.stop_telemetry()
    assert not any(isinstance(h, telemetry.TemplateLogHandler) for h in logging.getLogger("ibn_sina").handlers)
    assert telemetry.settings_from_env({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_LOGS_EXPORTER": "none"},
                                       service_name="x").logs is False


def test_no_log_call_formats_its_message_itself():
    """Log export sends the template only, so values must go in as arguments: an f-string or a % or .format()
    applied before the call would put them into the template."""
    import re
    from pathlib import Path

    src = Path(telemetry.__file__).parent
    call = r"\blog(?:ger)?\.(?:debug|info|warning|error|exception|critical)\(\s*"
    preformatted = r"(?:f[\"']|[\"'][^\"']*[\"']\s*(?:%|\.format))"
    pattern = re.compile(call + preformatted)
    offenders = [f"{p.relative_to(src)}:{n}" for p in src.rglob("*.py")
                 for n, line in enumerate(p.read_text().splitlines(), 1) if pattern.search(line)]
    assert offenders == []


def test_log_severity_names_match_the_shared_log_stream():
    """bayt-al-hikma's OtlpLogStream (0.19.0) sends OpenTelemetry's short names; Ibn Sina must send the same, so one
    OpenObserve query finds every platform's warnings and failures."""
    import logging

    from ibn_sina.telemetry import _SEVERITY, _SEVERITY_TEXT

    names = {lvl: _SEVERITY_TEXT[next(n for floor, n in _SEVERITY if lvl >= floor)]
             for lvl in (logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL)}
    assert names == {logging.INFO: "INFO", logging.WARNING: "WARN", logging.ERROR: "ERROR", logging.CRITICAL: "FATAL"}
