"""Which roles may do what. Each API route maps to one permission; roles grant permissions. The default policy
below follows the reuse guide's Keycloak layout (realm roles); a JSON file can replace the role grants.

Agent tools are permissions too ("tool:track_positions"), so a role can be allowed to chat but not to read
tracks, for example.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

READ = ["documents:read", "chat", "briefings:read", "entities:read", "positions:read", "anomalies:read",
        "workflows:read"]
DEFAULT_ROLES: dict[str, list[str]] = {
    "viewer": READ,
    "analyst": READ + ["agent", "tool:*", "workflows:run", "briefings:write", "documents:write", "entities:write",
                       "anomalies:feedback"],
    "reviewer": READ + ["agent", "tool:*", "workflows:run", "workflows:review", "briefings:write",
                        "documents:write", "entities:write", "anomalies:feedback"],
    "ingest": ["documents:write", "positions:write", "entities:feeds"],
    "auditor": READ + ["audit:read", "conversations:all"],
    "admin": ["*"],
}

# (methods, path pattern, permission). First match wins; an /api path that matches nothing needs "admin".
ROUTES: list[tuple[set[str], str, str]] = [
    ({"GET"}, r"/api/health", "public"),
    ({"GET"}, r"/api/ready", "public"),
    ({"GET"}, r"/api/whoami", "public"),
    ({"GET"}, r"/api/auth/config", "public"),
    ({"POST"}, r"/api/auth/logout", "authenticated"),
    ({"GET", "POST"}, r"/api/auth/revocations", "auth:revoke"),
    ({"DELETE"}, r"/api/auth/revocations/[^/]+", "auth:revoke"),
    ({"GET"}, r"/api/documents(/[^/]+(/chunks)?)?", "documents:read"),
    ({"GET"}, r"/api/chunks/[^/]+", "documents:read"),
    ({"POST", "DELETE"}, r"/api/documents(/[^/]+)?", "documents:write"),
    ({"POST"}, r"/api/chat", "chat"),
    ({"GET"}, r"/api/conversations(/[^/]+/messages)?", "chat"),
    ({"POST"}, r"/api/briefings/verify", "briefings:read"),
    ({"GET"}, r"/api/briefing-templates", "briefings:read"),
    ({"GET"}, r"/api/briefings(/[^/]+(/(file|html|markdown))?)?", "briefings:read"),
    ({"POST", "DELETE"}, r"/api/briefings(/[^/]+)?", "briefings:write"),
    ({"GET"}, r"/api/briefing-schedules", "briefings:read"),
    ({"POST", "PATCH", "DELETE"}, r"/api/briefing-schedules(/[^/]+(/run)?)?", "briefings:write"),
    ({"POST"}, r"/api/entities/rebuild", "admin"),
    ({"GET"}, r"/api/(entities|graph|entity-overrides|entity-links)(/.*)?", "entities:read"),
    ({"POST", "DELETE"}, r"/api/(entities/[^/]+/(merge|split|wikidata)|entity-(overrides|links)/[^/]+)",
     "entities:write"),
    ({"GET"}, r"/api/entity-feeds(/.*)?", "entities:read"),
    ({"PUT", "DELETE"}, r"/api/entity-feeds/[^/]+", "entities:feeds"),
    ({"POST"}, r"/api/agent(/stream)?", "agent"),
    ({"GET"}, r"/api/agent/tools", "agent"),
    ({"POST"}, r"/api/positions", "positions:write"),
    ({"GET"}, r"/api/positions(/stats)?", "positions:read"),
    ({"GET"}, r"/api/anomalies", "anomalies:read"),
    ({"POST"}, r"/api/anomalies/[^/]+/feedback", "anomalies:feedback"),
    ({"POST"}, r"/api/workflows", "workflows:run"),
    ({"GET"}, r"/api/workflows(/[^/]+(/(events|stream))?)?", "workflows:read"),
    ({"POST"}, r"/api/workflows/[^/]+/review", "workflows:review"),
    ({"GET"}, r"/api/audit(/verify|/export)?", "audit:read"),
]
_COMPILED = [(m, re.compile(p + r"/?"), perm) for m, p, perm in ROUTES]


class Policy:
    def __init__(self, roles: dict[str, list[str]] | None = None) -> None:
        self.roles = {k: list(v) for k, v in (roles or DEFAULT_ROLES).items()}

    @classmethod
    def load(cls, path: str | None) -> Policy:
        if not path:
            return cls()
        data = json.loads(Path(path).read_text())
        roles = data.get("roles")
        if not isinstance(roles, dict) or not all(isinstance(v, list) for v in roles.values()):
            raise ValueError(f"{path}: expected {{\"roles\": {{\"role\": [\"permission\", ...]}}}}")
        return cls(roles)

    def permissions(self, roles) -> frozenset[str]:
        return frozenset(p for r in roles for p in self.roles.get(r, []))

    @staticmethod
    def permission_for(method: str, path: str) -> str:
        for methods, rx, perm in _COMPILED:
            if method in methods and rx.fullmatch(path):
                return perm
        return "admin"
