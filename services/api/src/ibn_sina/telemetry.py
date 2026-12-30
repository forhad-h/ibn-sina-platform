"""OpenTelemetry traces and metrics, following bayt-al-hikma's telemetry conventions (``/telemetry``, 0.5.0).

Ibn Sina is Python and can't import the TypeScript package, so this module is a port of its contract, kept in
step field for field, as the reuse guide asks of Python and Go:

* settings come from the standard variables: ``OTEL_SERVICE_NAME``, ``OTEL_EXPORTER_OTLP_ENDPOINT``,
  ``OTEL_RESOURCE_ATTRIBUTES``, ``OTEL_TRACES_EXPORTER`` (otlp, console or none), ``OTEL_SDK_DISABLED`` and
  ``OTEL_METRIC_EXPORT_INTERVAL``; with no endpoint and no exporter set, nothing is exported;
* every service reports the same resource attributes: ``service.name``, ``service.version``,
  ``service.namespace`` (the platform, here ``ibn-sina``), ``deployment.environment.name`` and the older
  ``deployment.environment``;
* apps speak only OTLP/HTTP to an OpenTelemetry Collector; the backend is deployment configuration;
* no automatic instrumentation: the code paths that matter are instrumented by hand with ``span()``.

Spans and metrics never carry question text, answers, document content, names or user ids, because they leave
the classification boundary of the data: only sizes, counts, model names, tool names, outcomes and timings.

Logs go out too, over OTLP to the same Collector (``OTEL_LOGS_EXPORTER``: otlp or none, default as for traces),
from Ibn Sina's own loggers and uvicorn's error log, at INFO and above. The same boundary holds: a log record
carries its message template ("entity linking failed for %s: %s"), never the values filled into it, and an
exception's type, never its message or traceback text, plus the logger, the code location and the trace it
happened in. The full text stays in the process's own log (stdout).
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from opentelemetry import metrics, trace
from opentelemetry.trace import Status, StatusCode

NAMESPACE = "ibn-sina"
INSTRUMENTATION = "ibn_sina"
_EXPORTERS = ("otlp", "console", "none")


class TelemetryConfigError(ValueError):
    pass


@dataclass(frozen=True)
class TelemetrySettings:
    service_name: str
    exporter: str
    otlp_endpoint: str
    metric_interval_ms: int
    service_version: str | None = None
    namespace: str | None = None
    environment: str | None = None
    extra_attributes: Mapping[str, str] = field(default_factory=dict)
    logs: bool = True  # OTEL_LOGS_EXPORTER=none turns log export off while traces and metrics stay on


def parse_resource_attributes(raw: str | None) -> dict[str, str]:
    """``k1=v1,k2=v2`` with percent-decoded values, as the OpenTelemetry spec writes it."""
    out: dict[str, str] = {}
    for pair in (raw or "").split(","):
        eq = pair.find("=")
        if eq <= 0:
            continue
        key, value = pair[:eq].strip(), pair[eq + 1:].strip()
        if key:
            out[key] = unquote(value)
    return out


def settings_from_env(env: Mapping[str, str] | None = None, *, service_name: str, service_version: str | None = None,
                      namespace: str | None = NAMESPACE, environment: str | None = None,
                      exporter: str | None = None, otlp_endpoint: str | None = None,
                      metric_interval_ms: int | None = None) -> TelemetrySettings:
    env = os.environ if env is None else env

    def read(name: str) -> str | None:
        v = (env.get(name) or "").strip()
        return v or None

    extra = parse_resource_attributes(read("OTEL_RESOURCE_ATTRIBUTES"))
    endpoint = read("OTEL_EXPORTER_OTLP_ENDPOINT") or otlp_endpoint
    chosen = read("OTEL_TRACES_EXPORTER") or exporter or ("otlp" if endpoint else "none")
    if chosen not in _EXPORTERS:
        raise TelemetryConfigError(f"OTEL_TRACES_EXPORTER must be otlp, console or none, got {chosen!r}")
    if (read("OTEL_SDK_DISABLED") or "").lower() == "true":
        chosen = "none"
    try:
        interval = int(read("OTEL_METRIC_EXPORT_INTERVAL") or metric_interval_ms or 15000)
    except ValueError as exc:
        raise TelemetryConfigError("OTEL_METRIC_EXPORT_INTERVAL must be a number of milliseconds") from exc
    if interval < 1000:
        raise TelemetryConfigError("OTEL_METRIC_EXPORT_INTERVAL must be at least 1000 (ms)")
    return TelemetrySettings(
        service_name=read("OTEL_SERVICE_NAME") or service_name,
        service_version=extra.get("service.version") or service_version,
        namespace=extra.get("service.namespace") or namespace,
        environment=extra.get("deployment.environment.name") or extra.get("deployment.environment") or environment,
        exporter=chosen,
        otlp_endpoint=(endpoint or "http://localhost:4318").rstrip("/"),
        metric_interval_ms=interval,
        extra_attributes=extra,
        logs=(read("OTEL_LOGS_EXPORTER") or "otlp").lower() != "none",
    )


def resource_attributes(settings: TelemetrySettings) -> dict[str, str]:
    attrs = dict(settings.extra_attributes)
    attrs["service.name"] = settings.service_name
    if settings.service_version:
        attrs["service.version"] = settings.service_version
    if settings.namespace:
        attrs["service.namespace"] = settings.namespace
    if settings.environment:
        attrs["deployment.environment.name"] = settings.environment
        attrs["deployment.environment"] = settings.environment
    return attrs


LOGGERS = ("ibn_sina", "uvicorn.error")  # whose records are exported; not the root logger (libraries log URLs)
_SEVERITY = ((logging.CRITICAL, 21), (logging.ERROR, 17), (logging.WARNING, 13), (logging.INFO, 9))
# OpenTelemetry's short severity names, the ones bayt-al-hikma's OtlpLogStream (0.19.0) sends for every Node service,
# so one query (severity IN ('ERROR', 'FATAL'), severity = 'WARN') finds every platform's records in OpenObserve.
# Python's own names (WARNING, CRITICAL) would be missed by those queries.
_SEVERITY_TEXT = {21: "FATAL", 17: "ERROR", 13: "WARN", 9: "INFO", 5: "DEBUG"}


class TemplateLogHandler(logging.Handler):
    """Exports log records as OTLP logs with the message template and no values, inside the current trace."""

    def __init__(self, logger_provider: Any, level: int = logging.INFO) -> None:
        super().__init__(level)
        self._logger = logger_provider.get_logger(INSTRUMENTATION)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            try:  # the API's public name since 1.46
                from opentelemetry.logs import SeverityNumber
            except ImportError:
                from opentelemetry._logs import SeverityNumber

            number = next((n for lvl, n in _SEVERITY if record.levelno >= lvl), 5)
            attributes: dict[str, Any] = {
                "log.logger": record.name,
                "code.function.name": record.funcName,
                "code.file.path": f"{record.module}.py",
                "code.line.number": record.lineno,
            }
            if record.exc_info and record.exc_info[0] is not None:
                attributes["exception.type"] = record.exc_info[0].__name__
            self._logger.emit(timestamp=int(record.created * 1e9), severity_number=SeverityNumber(number),
                              severity_text=_SEVERITY_TEXT[number], body=_template(record), attributes=attributes)
        except Exception:  # noqa: BLE001 - logging must never fail the code that logs
            self.handleError(record)


def _template(record: logging.LogRecord) -> str:
    # Only a string message is a template; anything else (an exception, an object) would carry its own text.
    return record.msg if isinstance(record.msg, str) else f"<{type(record.msg).__name__}>"


@dataclass
class RunningTelemetry:
    settings: TelemetrySettings
    tracer_provider: Any
    meter_provider: Any
    logger_provider: Any = None
    log_handler: logging.Handler | None = None

    def force_flush(self) -> None:
        self.tracer_provider.force_flush()
        self.meter_provider.force_flush()
        if self.logger_provider is not None:
            self.logger_provider.force_flush()

    def shutdown(self) -> None:
        if self.log_handler is not None:
            for name in LOGGERS:
                logging.getLogger(name).removeHandler(self.log_handler)
        for p in (self.tracer_provider, self.meter_provider, self.logger_provider):
            if p is None:
                continue
            with contextlib.suppress(Exception):  # shutting down must never fail the process
                p.shutdown()


def _logs_sdk():
    try:  # the module's public name since SDK 1.46
        from opentelemetry.sdk import logs as sdk_logs
        from opentelemetry.sdk.logs import export as sdk_export
    except ImportError:
        from opentelemetry.sdk import _logs as sdk_logs
        from opentelemetry.sdk._logs import export as sdk_export
    return sdk_logs, sdk_export


def _otlp_log_exporter(endpoint: str):
    try:
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    except ImportError:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    return OTLPLogExporter(endpoint=endpoint)


_running: RunningTelemetry | None = None


def start_telemetry(settings: TelemetrySettings, *, span_exporter: Any = None,
                    metric_reader: Any = None, log_exporter: Any = None) -> RunningTelemetry:
    """Install tracer and meter providers for this process. Tests pass an in-memory exporter or reader.

    Providers are kept here rather than set globally, so a process (or a test run) can start telemetry more than
    once; ``tracer()`` and ``meter()`` read the running one.
    """
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

    global _running
    if _running is not None:
        _running.shutdown()
    resource = Resource.create(resource_attributes(settings))
    tp = TracerProvider(resource=resource)
    if span_exporter is not None:
        tp.add_span_processor(SimpleSpanProcessor(span_exporter))
    elif settings.exporter == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{settings.otlp_endpoint}/v1/traces")))
    elif settings.exporter == "console":
        tp.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    readers = []
    if metric_reader is not None:
        readers.append(metric_reader)
    elif settings.exporter == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        readers.append(PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{settings.otlp_endpoint}/v1/metrics"),
            export_interval_millis=settings.metric_interval_ms))
    elif settings.exporter == "console":
        readers.append(PeriodicExportingMetricReader(ConsoleMetricExporter(),
                                                     export_interval_millis=settings.metric_interval_ms))
    mp = MeterProvider(resource=resource, metric_readers=readers)
    lp, handler = None, None
    if log_exporter is not None or (settings.exporter == "otlp" and settings.logs):
        sdk_logs, sdk_export = _logs_sdk()
        lp = sdk_logs.LoggerProvider(resource=resource)
        if log_exporter is not None:
            lp.add_log_record_processor(sdk_export.SimpleLogRecordProcessor(log_exporter))
        else:
            lp.add_log_record_processor(sdk_export.BatchLogRecordProcessor(
                _otlp_log_exporter(f"{settings.otlp_endpoint}/v1/logs")))
        handler = TemplateLogHandler(lp)
        for name in LOGGERS:
            target = logging.getLogger(name)
            target.addHandler(handler)
            if target.getEffectiveLevel() > logging.INFO:
                target.setLevel(logging.INFO)
    _running = RunningTelemetry(settings, tp, mp, lp, handler)
    _instruments.clear()
    return _running


def running() -> RunningTelemetry | None:
    return _running


def stop_telemetry() -> None:
    global _running
    if _running is not None:
        _running.shutdown()
        _running = None
        _instruments.clear()


def tracer() -> trace.Tracer:
    if _running is None:
        return trace.NoOpTracer()
    return _running.tracer_provider.get_tracer(INSTRUMENTATION)


def meter() -> metrics.Meter:
    if _running is None:
        return metrics.NoOpMeter(INSTRUMENTATION)
    return _running.meter_provider.get_meter(INSTRUMENTATION)


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[trace.Span]:
    """Run a block inside a new active span. An exception is recorded, marks the span failed and is re-raised;
    the span always ends. (``withSpan`` in bayt-al-hikma.)"""
    with tracer().start_as_current_span(name, attributes=_clean(attributes), record_exception=False,
                                        set_status_on_exception=False) as s:
        try:
            yield s
        except Exception as exc:
            s.record_exception(exc)
            s.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def _clean(attrs: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in attrs.items() if v is not None}


# --- Instruments ------------------------------------------------------------------------------------------------
# Names follow the OpenTelemetry semantic conventions where one exists (HTTP server, GenAI client).

_instruments: dict[str, Any] = {}
_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)


def _instrument(name: str, factory):
    if name not in _instruments:
        _instruments[name] = factory(meter())
    return _instruments[name]


def record_request(method: str, route: str, status: int, seconds: float) -> None:
    _instrument("http", lambda m: m.create_histogram(
        "http.server.request.duration", unit="s", description="Duration of HTTP server requests",
        explicit_bucket_boundaries_advisory=_DURATION_BUCKETS)).record(
        seconds, {"http.request.method": method, "http.route": route, "http.response.status_code": status})


def record_tokens(system: str, model: str, operation: str, usage: Mapping[str, Any] | None) -> None:
    if not usage:
        return
    hist = _instrument("tokens", lambda m: m.create_histogram(
        "gen_ai.client.token.usage", unit="{token}", description="Tokens used by model calls"))
    for kind, key in (("input", "input_tokens"), ("output", "output_tokens")):
        n = usage.get(key)
        if isinstance(n, int) and n >= 0:
            hist.record(n, {"gen_ai.system": system, "gen_ai.request.model": model,
                            "gen_ai.operation.name": operation, "gen_ai.token.type": kind})


def count(name: str, description: str, attributes: Mapping[str, Any] | None = None, value: int = 1) -> None:
    _instrument(name, lambda m: m.create_counter(name, description=description)).add(value, _clean(attributes or {}))


def model_system(model_id: str) -> tuple[str, str]:
    """``anthropic:claude-...`` -> ("anthropic", "claude-..."); used for GenAI attributes."""
    system, _, model = (model_id or "").partition(":")
    return (system or "unknown", model or model_id or "unknown")


class Timer:
    def __init__(self) -> None:
        self.start = time.perf_counter()

    @property
    def seconds(self) -> float:
        return time.perf_counter() - self.start
