"""Phase 3 endpoints: entities, dossiers, the graph, analyst merge/split decisions, feeds and exports."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from ibn_sina.api.routes import _check_uuid, _svc
from ibn_sina.entities.export import FORMATS, export
from ibn_sina.entities.feeds import FeedError
from ibn_sina.entities.models import ENTITY_TYPES, Entity, LinkOverride, Override
from ibn_sina.entities.service import EntityNotFound

router = APIRouter(prefix="/api")


class EntityOut(BaseModel):
    id: str
    name: str
    type: str
    aliases: list[str]
    identifiers: dict[str, list[str]]
    wikidata_id: str | None
    mention_count: int
    document_count: int
    confidence: float | None = None
    resolution: list[dict[str, Any]] = []
    wikidata_by_analyst: bool = False  # an analyst set this link (or said there is none), not the linker

    @classmethod
    def of(cls, e: Entity) -> EntityOut:
        return cls(**e.to_dict())


class EntityPage(BaseModel):
    total: int
    items: list[EntityOut]


class MergeIn(BaseModel):
    other_id: str
    note: str = Field(default="", max_length=500)


class SplitIn(BaseModel):
    names: list[str] = Field(min_length=1)
    note: str = Field(default="", max_length=500)


class LinkIn(BaseModel):
    wikidata_id: str | None = Field(default=None, max_length=32, description="like Q842; null for no item")
    note: str = Field(default="", max_length=500)


class LinkOut(BaseModel):
    id: str
    key: str
    wikidata_id: str | None
    note: str

    @classmethod
    def of(cls, link: LinkOverride) -> LinkOut:
        return cls(id=link.id, key=link.key, wikidata_id=link.wikidata_id, note=link.note)


class OverrideOut(BaseModel):
    id: str
    key_a: str
    key_b: str
    decision: str
    note: str

    @classmethod
    def of(cls, o: Override) -> OverrideOut:
        return cls(id=o.id, key_a=o.key_a, key_b=o.key_b, decision=o.decision, note=o.note)


def _entity_or_404(request: Request, entity_id: str) -> Entity:
    _check_uuid(entity_id, "entity")
    try:
        return _svc(request).entities.get(entity_id)
    except EntityNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "entity not found") from exc


@router.get("/entities", response_model=EntityPage)
def list_entities(request: Request, q: str | None = Query(default=None, max_length=200),
                  type: str | None = Query(default=None), limit: int = Query(default=50, ge=1, le=500),
                  offset: int = Query(default=0, ge=0)) -> EntityPage:
    """Search by name, alias or identifier ("Kestrel Dawn", "MSMA", "9481738"), optionally by type."""
    if type is not None and type not in ENTITY_TYPES:
        raise HTTPException(422, f"type must be one of {', '.join(ENTITY_TYPES)}")
    items, total = _svc(request).entities.search(q, type, limit, offset)
    return EntityPage(total=total, items=[EntityOut.of(e) for e in items])


@router.get("/entities/stats")
def entity_stats(request: Request) -> dict:
    return _svc(request).entities.stats()


@router.post("/entities/rebuild")
async def rebuild_entities(request: Request) -> dict:
    """Re-extract every document (after changing the extractor) and re-resolve."""
    return await run_in_threadpool(_svc(request).entities.rebuild)


@router.get("/entities/{entity_id}", response_model=EntityOut)
def get_entity(request: Request, entity_id: str) -> EntityOut:
    return EntityOut.of(_entity_or_404(request, entity_id))


@router.get("/entities/{entity_id}/dossier")
async def entity_dossier(request: Request, entity_id: str, summary: bool = True) -> dict:
    """Everything known about one entity, each fact with the passages (or feed records) that state it."""
    _entity_or_404(request, entity_id)
    return await run_in_threadpool(_svc(request).entities.dossier, entity_id, summary)


@router.get("/entities/{entity_id}/mentions")
def entity_mentions(request: Request, entity_id: str, limit: int = Query(default=100, ge=1, le=1000)) -> list:
    _entity_or_404(request, entity_id)
    s = _svc(request).entities
    return [{"text": m.text, "method": m.method, "confidence": m.confidence, **s._cite(m)}
            for m in s.graph.mentions_of(entity_id, limit)]


@router.get("/entities/{entity_id}/graph")
def entity_graph(request: Request, entity_id: str, depth: int = Query(default=1, ge=1, le=3),
                 limit: int = Query(default=40, ge=2, le=300), co_mentions: bool = True,
                 min_evidence: int = Query(default=1, ge=1)) -> dict:
    _entity_or_404(request, entity_id)
    return _svc(request).entities.subgraph(entity_id, depth, limit, co_mentions, min_evidence)


@router.get("/entities/{entity_id}/relations/{other_id}")
def relation_evidence(request: Request, entity_id: str, other_id: str, type: str | None = None,
                      limit: int = Query(default=20, ge=1, le=200)) -> list:
    """The sentences that link two entities."""
    _entity_or_404(request, entity_id)
    _entity_or_404(request, other_id)
    return _svc(request).entities.relation_evidence(entity_id, other_id, type, limit)


@router.post("/entities/{entity_id}/merge", response_model=EntityOut)
async def merge_entities(request: Request, entity_id: str, body: MergeIn) -> EntityOut:
    """Record that two entities are the same; kept across rebuilds until the override is deleted."""
    one, other = _entity_or_404(request, entity_id), _entity_or_404(request, body.other_id)
    if entity_id == body.other_id:
        raise HTTPException(422, "an entity can't be merged with itself")
    try:
        merged = await run_in_threadpool(_svc(request).entities.merge, entity_id, body.other_id, body.note)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _svc(request).audit.record("entity.merge", merged.canonical_name, "ok",
                               {"names": [one.canonical_name, other.canonical_name], "type": one.entity_type,
                                "entity_id": merged.id, "note": body.note})
    return EntityOut.of(merged)


@router.post("/entities/{entity_id}/split", response_model=list[EntityOut])
async def split_entity(request: Request, entity_id: str, body: SplitIn) -> list[EntityOut]:
    """Separate some of an entity's names from the rest (e.g. two different people who share a surname)."""
    _entity_or_404(request, entity_id)
    try:
        parts = await run_in_threadpool(_svc(request).entities.split, entity_id, body.names, body.note)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _svc(request).audit.record("entity.split", ", ".join(body.names), "ok",
                               {"names": body.names, "into": [e.canonical_name for e in parts],
                                "entity_id": entity_id, "note": body.note})
    return [EntityOut.of(e) for e in parts]


@router.post("/entities/{entity_id}/wikidata", response_model=EntityOut)
async def set_wikidata_link(request: Request, entity_id: str, body: LinkIn) -> EntityOut:
    """Correct which Wikidata item this entity is, or record that it is none of them (null)."""
    _entity_or_404(request, entity_id)
    try:
        ent = await run_in_threadpool(_svc(request).entities.set_link, entity_id, body.wikidata_id, body.note)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _svc(request).audit.record("entity.link", ent.canonical_name, "ok",
                               {"wikidata_id": ent.wikidata_id, "entity_id": ent.id, "note": body.note})
    return EntityOut.of(ent)


@router.delete("/entities/{entity_id}/wikidata", response_model=EntityOut)
async def clear_wikidata_link(request: Request, entity_id: str) -> EntityOut:
    """Drop this entity's correction, so the linker may look its name up again."""
    _entity_or_404(request, entity_id)
    ent = await run_in_threadpool(_svc(request).entities.clear_link, entity_id)
    if ent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this entity's link was not set by an analyst")
    _svc(request).audit.record("entity.link_cleared", ent.canonical_name, "ok",
                               {"wikidata_id": ent.wikidata_id, "entity_id": ent.id})
    return EntityOut.of(ent)


@router.get("/entity-links", response_model=list[LinkOut])
def list_link_overrides(request: Request) -> list[LinkOut]:
    return [LinkOut.of(link) for link in _svc(request).entities.link_overrides()]


@router.delete("/entity-links/{link_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_link_override(request: Request, link_id: str) -> None:
    """Drop a correction, so the linker may look the name up again."""
    _check_uuid(link_id, "link")
    gone = next((c for c in _svc(request).entities.link_overrides() if c.id == link_id), None)
    if not await run_in_threadpool(_svc(request).entities.delete_link_override, link_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "link correction not found")
    _svc(request).audit.record("entity.link_cleared", gone.key if gone else link_id, "ok",
                               {"was": gone.wikidata_id if gone else None, "link_id": link_id})


@router.get("/entity-overrides", response_model=list[OverrideOut])
def list_overrides(request: Request) -> list[OverrideOut]:
    return [OverrideOut.of(o) for o in _svc(request).entities.overrides()]


@router.delete("/entity-overrides/{override_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_override(request: Request, override_id: str) -> None:
    _check_uuid(override_id, "override")
    gone = next((o for o in _svc(request).entities.overrides() if o.id == override_id), None)
    if not await run_in_threadpool(_svc(request).entities.delete_override, override_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "override not found")
    _svc(request).audit.record("entity.decision_undone", f"{gone.key_a} / {gone.key_b}" if gone else override_id,
                               "ok", {"decision": gone.decision if gone else None, "override_id": override_id})


@router.get("/graph")
def whole_graph(request: Request, limit: int = Query(default=60, ge=2, le=500), co_mentions: bool = True,
                min_evidence: int = Query(default=1, ge=1)) -> dict:
    """The most connected entities and the edges between them."""
    return _svc(request).entities.subgraph(None, 1, limit, co_mentions, min_evidence)


@router.get("/graph/path")
def graph_path(request: Request, source: str = Query(alias="from"), target: str = Query(alias="to"),
               max_hops: int = Query(default=4, ge=1, le=6), co_mentions: bool = True) -> dict:
    """How two entities are connected: the shortest chain of relations, each step with its evidence."""
    _entity_or_404(request, source)
    _entity_or_404(request, target)
    steps = _svc(request).entities.path(source, target, max_hops, co_mentions)
    return {"found": bool(steps), "steps": steps}


@router.get("/graph/export")
def graph_export(request: Request, format: str = "cypher", co_mentions: bool | None = None) -> PlainTextResponse:
    if format not in FORMATS:
        raise HTTPException(422, f"format must be one of {', '.join(FORMATS)}")
    media = {"cypher": "text/plain", "graphml": "application/xml", "json": "application/json"}[format]
    ext = {"cypher": "cypher", "graphml": "graphml", "json": "json"}[format]
    return PlainTextResponse(export(_svc(request).entities.graph, format, co_mentions), media_type=media,
                             headers={"Content-Disposition": f'attachment; filename="ibn-sina-graph.{ext}"'})


@router.get("/entity-feeds")
def list_feeds(request: Request) -> list:
    return _svc(request).entities.graph.list_feeds()


@router.put("/entity-feeds/{source}")
async def import_feed(request: Request, source: str, records: list[dict[str, Any]]) -> dict:
    """Replace a feed's records (vessel registry, sanctions list, upstream OSINT) with the posted list."""
    try:
        return await run_in_threadpool(_svc(request).entities.import_feed, source, records)
    except (FeedError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.delete("/entity-feeds/{source}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_feed(request: Request, source: str) -> None:
    if not await run_in_threadpool(_svc(request).entities.delete_feed, source):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feed not found")


@router.get("/entity-feeds/records/{record_id}")
def feed_record(request: Request, record_id: str) -> dict:
    _check_uuid(record_id, "feed record")
    r = _svc(request).entities.graph.get_feed_record(record_id)
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feed record not found")
    return {"id": r.id, "source": r.source, "record_id": r.record_id, "record": r.record,
            "observed_at": r.observed_at}
