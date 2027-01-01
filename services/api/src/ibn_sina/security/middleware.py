"""Authentication, authorisation and audit for every /api request, as plain ASGI middleware so the principal
set here is the one the endpoint (and its thread pool) sees."""

from __future__ import annotations

import json
import re
import time

from starlette.concurrency import run_in_threadpool

from ibn_sina.security import Principal, set_current
from ibn_sina.security.auth import AuthError
from ibn_sina.security.policy import Policy

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
# Endpoints that write their own, richer audit record (ai.chat, ai.agent): no second api.request record.
SELF_AUDITED = re.compile(r"/api/(chat|agent|agent/stream|entities/[^/]+/(merge|split|wikidata)"
                          r"|entity-(overrides|links)/[^/]+)/?")


class SecurityMiddleware:
    def __init__(self, app, get_services) -> None:
        self.app = app
        self.get_services = get_services

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api"):
            return await self.app(scope, receive, send)
        services = self.get_services(scope)
        if services is None:  # not started yet
            return await self.app(scope, receive, send)
        method, path = scope["method"], scope["path"]
        if method == "OPTIONS":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        permission = Policy.permission_for(method, path)
        try:
            # Token checks can hit the database (revocations): never on the event loop.
            principal = await run_in_threadpool(services.auth.authenticate, headers.get("authorization"))
        except AuthError as exc:
            if permission == "public":
                # Public routes still answer, as anonymous; /api/whoami tells the caller its token was refused.
                refused = ("none" if not headers.get("authorization")
                           else "unavailable" if exc.code == "unavailable" else "refused")
                principal = Principal("anonymous", (), "UNCLASSIFIED", refused, frozenset())
            elif exc.code == "unavailable":
                return await _json(send, 503, {"detail": "sign-in check unavailable: the identity provider's keys "
                                                         "could not be fetched"})
            else:
                await _audit(services, Principal("unauthenticated", (), "UNCLASSIFIED", "none"), "auth.denied",
                             f"{method} {path}", "denied", {"reason": str(exc)})
                return await _json(send, 401, {"detail": "authentication required"},
                                   [(b"www-authenticate", b'Bearer realm="ibn-sina"')])
        token = set_current(principal)
        try:
            if permission not in ("public", "authenticated") and not principal.can(permission):
                await _audit(services, principal, "policy.denied", f"{method} {path}", "denied",
                             {"permission": permission})
                return await _json(send, 403, {"detail": f"your roles do not allow {permission}"})
            status = {"code": 500}
            started = time.perf_counter()

            async def capture(message):
                if message["type"] == "http.response.start":
                    status["code"] = message["status"]
                await send(message)

            try:
                await self.app(scope, receive, capture)
            finally:
                if (method in MUTATING or path.endswith(("/file", "/html", "/markdown"))) \
                        and not SELF_AUDITED.fullmatch(path):
                    await _audit(services, principal, "api.request", f"{method} {path}",
                                 "ok" if status["code"] < 400 else "error",
                                 {"status": status["code"], "permission": permission,
                                  "ms": int((time.perf_counter() - started) * 1000)})
        finally:
            _reset(token)


async def _audit(services, principal: Principal, *args) -> None:
    """Audit appends wait on the database (and on other processes' appends): run them off the event loop, as
    the principal the record is about."""
    def write():
        token = set_current(principal)
        try:
            services.audit.record(*args)
        finally:
            _reset(token)

    await run_in_threadpool(write)


def _reset(token) -> None:
    from ibn_sina.security import _current

    _current.reset(token)


async def _json(send, status: int, body: dict, extra: list | None = None) -> None:
    data = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
                            *(extra or [])]})
    await send({"type": "http.response.body", "body": data})
