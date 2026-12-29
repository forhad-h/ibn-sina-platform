"""Phase 7: who is asking (authentication), what they may do (policy), what they may see (clearance) and a
tamper-evident record of what the AI did for them (the audit log).

The current principal lives in a context variable for the request (and is carried into the background threads
that streaming answers and workflows use), so the retriever, the entity service and the stores can filter by
clearance without every function taking a user argument.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime

from ibn_sina.briefing import classification as cls


@dataclass(frozen=True)
class Principal:
    user: str
    roles: tuple[str, ...] = ()
    clearance: str | None = None  # None: may see every classification (no auth configured, or the system)
    method: str = "none"  # none | token | oidc | system | refused | unavailable (a token was sent and refused, or
    # could not be checked, on a public route)
    permissions: frozenset[str] = field(default_factory=frozenset)
    # The token behind this principal, for revocation: "jti:<id>" or "sha256:<hex>", when it was issued and when
    # it expires (OIDC), and the subject claim. None for no-auth and the system.
    token_id: str | None = None
    issued_at: datetime | None = None
    expires_at: datetime | None = None
    subject: str | None = None

    def can(self, permission: str) -> bool:
        if "*" in self.permissions or permission in self.permissions:
            return True
        prefix = permission.split(":", 1)[0]
        return f"{prefix}:*" in self.permissions

    def sees(self, label: str | None) -> bool:
        """Whether this principal's clearance covers material marked ``label``."""
        return self.clearance is None or cls.level(label).rank <= cls.level(self.clearance).rank

    def to_dict(self) -> dict:
        return {"user": self.user, "roles": list(self.roles), "clearance": self.clearance, "method": self.method}
        # token_id is never shown: for API tokens it is derived from the secret


UNRESTRICTED = Principal("anonymous", ("admin",), None, "none", frozenset({"*"}))
SYSTEM = Principal("system", ("system",), None, "system", frozenset({"*"}))
_current: contextvars.ContextVar[Principal] = contextvars.ContextVar("ibn_sina_principal", default=UNRESTRICTED)


def current() -> Principal:
    return _current.get()


@contextmanager
def acting_as(principal: Principal) -> Iterator[Principal]:
    token = _current.set(principal)
    try:
        yield principal
    finally:
        _current.reset(token)


def set_current(principal: Principal) -> contextvars.Token:
    return _current.set(principal)


def user_id(principal: Principal | None = None) -> str:
    """A stable UUID for the principal (conversations store their owner as a UUID)."""
    import uuid

    from ibn_sina.store.base import ANONYMOUS_USER

    p = principal or current()
    if p.method in ("none", "system"):
        return ANONYMOUS_USER
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ibn-sina:{p.method}:{p.user}"))


def single_user(principal: Principal | None = None) -> bool:
    """No sign-in configured (or the service itself): everything belongs to the one anonymous user."""
    return (principal or current()).method in ("none", "system")


def may_read_owned(owner: str | None, principal: Principal | None = None) -> bool:
    """Conversations and analyses are private to whoever started them. ``conversations:all`` (auditors and
    admins) lets a principal read anyone's; a record with no owner belongs to the anonymous user."""
    p = principal or current()
    if single_user(p) or p.can("conversations:all"):
        return True
    from ibn_sina.store.base import ANONYMOUS_USER

    return (owner or ANONYMOUS_USER) == user_id(p)


def may_continue_owned(owner: str | None, principal: Principal | None = None) -> bool:
    """Adding to a conversation is for its owner only: reading someone's chat never lets you write into it."""
    p = principal or current()
    if single_user(p):
        return True
    from ibn_sina.store.base import ANONYMOUS_USER

    return (owner or ANONYMOUS_USER) == user_id(p)


def visible_document_ids(store, wanted: list[str] | None = None) -> list[str] | None:
    """Documents the current principal may read, as a retrieval scope. None means "no restriction" (everything
    is visible and no scope was asked for), so unrestricted searches keep their fast path."""
    p = current()
    if p.clearance is None:
        return wanted
    docs = store.list_documents()
    hidden = {d.id for d in docs if not p.sees(d.classification)}
    if not hidden:
        return wanted
    allowed = [d.id for d in docs if d.id not in hidden]
    return [d for d in wanted if d not in hidden] if wanted is not None else allowed
