from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status
from pydantic import BaseModel, Field

from ibn_sina import __version__, security, telemetry
from ibn_sina.api.schemas import (
    ChatRequest,
    ChatResponse,
    ChunkOut,
    DocumentOut,
    MessageOut,
    UploadResult,
)
from ibn_sina.briefing import classification as cls
from ibn_sina.ingest import UnsupportedFileType
from ibn_sina.rag.pipeline import ConversationNotFound
from ibn_sina.security import current as current_principal
from ibn_sina.services import Services

router = APIRouter(prefix="/api")


def _svc(request: Request) -> Services:
    return request.app.state.services


def _check_uuid(value: str, what: str) -> None:
    try:
        uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found") from exc


@router.get("/ready")
def ready(request: Request):
    """Readiness for a load balancer or Kubernetes: the database answers. /api/health only says the process is up."""
    from fastapi.responses import JSONResponse

    try:
        _svc(request).store.ping()
    except Exception as exc:  # noqa: BLE001 - any failure means "don't send traffic here yet"
        return JSONResponse({"status": "unavailable", "detail": type(exc).__name__}, status_code=503)
    return {"status": "ready"}


@router.get("/health")
def health(request: Request) -> dict:
    s = _svc(request)
    return {
        "status": "ok",
        "version": __version__,
        "store": s.settings.store,
        "embedder": s.embedder.name,
        "reranker": s.reranker.name if s.reranker else None,
        "llm": s.llm.name,
        "entity_extractor": s.entities.extractor.name if s.settings.entities_enabled else None,
        "graph_retrieval": s.settings.graph_retrieval,
        "agent": s.agent.runner.name,
        "auth": s.settings.auth,
        "environment": s.settings.environment,
        "air_gap": s.settings.air_gap,
        "pii_redaction": s.settings.pii_redaction,
        "injection_guard": s.settings.injection_guard,
        "safety": s.safety.classifier.name if s.safety and s.safety.enabled else "off",
        "telemetry": (lambda t: t.settings.exporter if t else "none")(telemetry.running()),
    }


@router.get("/auth/config")
def auth_config(request: Request) -> dict[str, Any]:
    """Public: how the web page signs in (no auth, a pasted token, or OIDC with these endpoints)."""
    s = _svc(request)
    return s.auth.web_config(s.settings)


class RevokeIn(BaseModel):
    """Exactly one of: a user (everything issued to them until now), an OIDC token id, or an API token's SHA-256."""

    user: str | None = Field(default=None, min_length=1, max_length=200)
    jti: str | None = Field(default=None, min_length=1, max_length=200)
    token_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    reason: str | None = Field(default=None, max_length=500)


@router.post("/auth/logout")
def logout(request: Request) -> dict[str, Any]:
    """Revoke the access token this request was made with (OIDC). API tokens are shared secrets configured by an
    administrator, so signing out of the page leaves them valid; an admin revokes those."""
    s = _svc(request)
    p = security.current()
    if p.method != "oidc" or not p.token_id:
        return {"revoked": False}
    s.auth.revocations.add(p.token_id, p.user, reason="signed out", expires_at=p.expires_at)
    s.audit.record("auth.logout", p.user, "ok", {})
    return {"revoked": True}


@router.get("/auth/revocations")
def revocations(request: Request) -> list[dict[str, Any]]:
    return [r.to_dict() for r in _svc(request).auth.revocations.list()]


@router.post("/auth/revocations", status_code=201)
def revoke(request: Request, body: RevokeIn) -> dict[str, Any]:
    given = [k for k in ("user", "jti", "token_sha256") if getattr(body, k)]
    if len(given) != 1:
        raise HTTPException(422, "give exactly one of user, jti or token_sha256")
    key = {"user": "user:", "jti": "jti:", "token_sha256": "sha256:"}[given[0]] + getattr(body, given[0]).strip()
    s = _svc(request)
    r = s.auth.revocations.add(key.lower() if given[0] == "token_sha256" else key, security.current().user,
                               reason=body.reason)
    s.audit.record("auth.revoke", r.key if not r.key.startswith("sha256:") else r.key[:19], "ok",
                   {"reason": body.reason})
    return r.to_dict()


@router.delete("/auth/revocations/{key}", status_code=204)
def unrevoke(request: Request, key: str) -> None:
    s = _svc(request)
    if not s.auth.revocations.remove(key):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such revocation")
    s.audit.record("auth.unrevoke", key if not key.startswith("sha256:") else key[:19], "ok", {})


@router.get("/whoami")
def whoami() -> dict:
    """Who the request is acting as, with roles, clearance and permissions. A token that was sent and refused
    (expired, revoked, signed out elsewhere, not valid) gets 401, so a client can tell that from no token at all."""
    p = current_principal()
    if p.method == "unavailable":
        raise HTTPException(503, "sign-in check unavailable: the identity provider's keys could not be fetched")
    if p.method == "refused":
        raise HTTPException(401, "your sign-in has ended or the token is not valid", {"WWW-Authenticate": "Bearer"})
    return {**p.to_dict(), "permissions": sorted(p.permissions)}


@router.get("/audit")
def audit_records(request: Request, after: int = 0, limit: int = 200) -> list[dict]:
    return _svc(request).audit.records(max(0, after), max(1, min(limit, 1000)))


@router.get("/audit/verify")
def audit_verify(request: Request) -> dict:
    """Walk the hash chain and report the first broken record, if any."""
    return _svc(request).audit.verify()


@router.get("/audit/export")
def audit_export(request: Request) -> dict:
    """The chain as bayt-al-hikma's verifyAuditChain reads it: {format, anchor, rows: [{prevHash, hash, record}]}."""
    return _svc(request).audit.export_chain()


@router.post("/documents", response_model=list[UploadResult])
async def upload_documents(request: Request, files: list[UploadFile] = File(...),
                           classification: str = Form("UNCLASSIFIED", max_length=64)) -> list[UploadResult]:
    """Index files. ``classification`` marks every file in the upload; briefings citing them inherit it."""
    s = _svc(request)
    classification = cls.normalize(classification)
    limit = s.settings.max_upload_mb * 1024 * 1024
    results: list[UploadResult] = []
    for f in files:
        name = f.filename or "upload"
        data = await f.read(limit + 1)
        if len(data) > limit:
            results.append(UploadResult(filename=name, created=False,
                                        error=f"File is larger than {s.settings.max_upload_mb} MB."))
            continue
        try:
            res = s.ingestor.ingest_bytes(name, data, f.content_type, classification=classification)
        except UnsupportedFileType as exc:
            results.append(UploadResult(filename=name, created=False, error=str(exc)))
            continue
        results.append(UploadResult(filename=name, created=res.created, document=DocumentOut.of(res.document)))
    if results and all(r.error for r in results):
        raise HTTPException(422, [r.model_dump() for r in results])
    return results


@router.get("/documents", response_model=list[DocumentOut])
def list_documents(request: Request) -> list[DocumentOut]:
    p = current_principal()
    return [DocumentOut.of(d) for d in _svc(request).store.list_documents() if p.sees(d.classification)]


def _visible_document(request: Request, document_id: str):
    d = _svc(request).store.get_document(document_id)
    if d is None or not current_principal().sees(d.classification):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    return d


@router.get("/documents/{document_id}", response_model=DocumentOut)
def get_document(request: Request, document_id: str) -> DocumentOut:
    _check_uuid(document_id, "document")
    return DocumentOut.of(_visible_document(request, document_id))


@router.get("/documents/{document_id}/chunks", response_model=list[ChunkOut])
def get_document_chunks(request: Request, document_id: str) -> list[ChunkOut]:
    _check_uuid(document_id, "document")
    d = _visible_document(request, document_id)
    return [ChunkOut.of(c, d.title) for c in _svc(request).store.get_chunks(document_id)]


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_document(request: Request, document_id: str) -> None:
    _check_uuid(document_id, "document")
    s = _svc(request)
    _visible_document(request, document_id)
    if not s.store.delete_document(document_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    if s.settings.entities_enabled:
        s.entities.on_document_deleted(document_id)


@router.get("/chunks/{chunk_id}", response_model=ChunkOut)
def get_chunk(request: Request, chunk_id: str) -> ChunkOut:
    _check_uuid(chunk_id, "chunk")
    found = _svc(request).store.get_chunk(chunk_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "chunk not found")
    doc = _svc(request).store.get_document(found[0].document_id)
    if doc is None or not current_principal().sees(doc.classification):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "chunk not found")
    return ChunkOut.of(*found)


@router.post("/chat", response_model=ChatResponse)
def chat(request: Request, body: ChatRequest) -> ChatResponse:
    s = _svc(request)
    if body.conversation_id is not None:
        _check_uuid(body.conversation_id, "conversation")
    try:
        answer = s.pipeline.ask(body.question, body.conversation_id, body.top_k)
    except ConversationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return ChatResponse.of(answer)


@router.get("/conversations")
def conversations(request: Request, limit: int = 50, everyone: bool = False) -> list[dict[str, Any]]:
    """The caller's own conversations, newest first. ``everyone=true`` lists all users' conversations and needs
    the conversations:all permission (auditors and admins)."""
    s = _svc(request)
    p = security.current()
    if everyone and not (security.single_user(p) or p.can("conversations:all")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "listing everyone's conversations needs conversations:all")
    who = None if everyone or security.single_user(p) else security.user_id(p)
    return s.store.list_conversations(who, max(1, min(limit, 200)))


@router.get("/conversations/{conversation_id}/messages", response_model=list[MessageOut])
def conversation_messages(request: Request, conversation_id: str) -> list[MessageOut]:
    _check_uuid(conversation_id, "conversation")
    s = _svc(request)
    owner = s.store.conversation_owner(conversation_id)
    if owner is None or not security.may_read_owned(owner):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found")
    return [MessageOut(id=m.id, role=m.role, content=m.content, citations=m.citations, model_id=m.model_id,
                       latency_ms=m.latency_ms, created_at=m.created_at, tool_calls=m.tool_calls)
            for m in s.store.get_messages(conversation_id)]
