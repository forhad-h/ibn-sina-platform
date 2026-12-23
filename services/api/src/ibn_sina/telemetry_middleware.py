"""One span and one duration measurement per HTTP request, named by the route template (never the raw path,
which carries ids)."""

from __future__ import annotations

import time

from opentelemetry.trace import SpanKind, Status, StatusCode

from ibn_sina import telemetry


class TelemetryMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        method = scope["method"]
        status = {"code": 500}
        started = time.perf_counter()

        async def capture(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        with telemetry.tracer().start_as_current_span(
                f"HTTP {method}", kind=SpanKind.SERVER, record_exception=False, set_status_on_exception=False,
                attributes={"http.request.method": method, "url.scheme": scope.get("scheme", "http")}) as span:
            try:
                await self.app(scope, receive, capture)
            except Exception as exc:
                span.record_exception(exc)
                raise
            finally:
                route = getattr(scope.get("route"), "path", None) or ("/" if scope["path"] == "/" else "unmatched")
                span.update_name(f"{method} {route}")
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status["code"])
                if status["code"] >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                telemetry.record_request(method, route, status["code"], time.perf_counter() - started)
                if status["code"] in (401, 403):
                    telemetry.count("ibn_sina.auth.denied", "Requests refused by sign-in or role policy",
                                    {"http.response.status_code": status["code"]})
