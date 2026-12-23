"""Phase 2 endpoints: the research assistant (plain and streamed) and the position-event feed it reads."""

from __future__ import annotations

import contextvars
import json
import queue
import threading
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ibn_sina.agent import TOOL_SPECS
from ibn_sina.agent.tools import Toolbox, ToolError
from ibn_sina.api.routes import _check_uuid, _svc
from ibn_sina.positions import InvalidPositionEvent, ingest, load_jsonl
from ibn_sina.rag.pipeline import ConversationNotFound

router = APIRouter(prefix="/api")


class AgentIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = None


def _check(body: AgentIn) -> None:
    if body.conversation_id is not None:
        _check_uuid(body.conversation_id, "conversation")


@router.post("/agent")
def agent(request: Request, body: AgentIn) -> dict[str, Any]:
    """Answer with tool calls: documents, the entity graph and position feeds. Returns the answer, its numbered
    sources, every tool call and a verification report."""
    _check(body)
    try:
        return _svc(request).agent.run(body.question, body.conversation_id).to_dict()
    except ConversationNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/agent/stream")
def agent_stream(request: Request, body: AgentIn) -> StreamingResponse:
    """The same as /api/agent, as server-sent events: start, plan, tool_call, tool_result, answer (or error)."""
    _check(body)
    s = _svc(request)
    if body.conversation_id is not None:
        from ibn_sina.security import may_continue_owned

        owner = s.store.conversation_owner(body.conversation_id)
        if owner is None or not may_continue_owned(owner):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found")
    events: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def work() -> None:
        try:
            s.agent.run(body.question, body.conversation_id, emit=events.put)
        except Exception as exc:  # reported to the client; the stream must still end
            events.put({"type": "error", "detail": str(exc) if isinstance(exc, ValueError) else
                        f"the assistant failed ({type(exc).__name__})"})
        finally:
            events.put(None)

    ctx = contextvars.copy_context()  # the caller's principal travels with the work
    threading.Thread(target=ctx.run, args=(work,), daemon=True).start()

    def stream() -> Iterator[str]:
        while (event := events.get()) is not None:
            yield f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/agent/tools")
def agent_tools() -> list[dict[str, Any]]:
    return TOOL_SPECS


# ------------------------------------------------------------------------------------------------------------
# Position events v1 (bayt-al-hikma), pushed by al-Idrisi, Ibn Majid or any AIS / ADS-B source.

@router.post("/positions")
async def add_positions(request: Request) -> dict[str, Any]:
    """Body: a JSON array of position events, {"events": [...]}, one event, or JSON Lines
    (Content-Type application/x-ndjson). Each event is validated against position-event.v1."""
    raw = (await request.body()).decode("utf-8", "replace")
    ctype = request.headers.get("content-type", "")
    try:
        if "ndjson" in ctype or "jsonl" in ctype:
            events = load_jsonl(raw)
        else:
            data = json.loads(raw or "null")
            events = data.get("events", [data]) if isinstance(data, dict) else data
            if not isinstance(events, list):
                raise InvalidPositionEvent("expected a JSON array of position events")
    except (json.JSONDecodeError, InvalidPositionEvent) as exc:
        raise HTTPException(422, str(exc) if isinstance(exc, InvalidPositionEvent) else "body is not JSON") from exc
    if len(events) > 50_000:
        raise HTTPException(413, "at most 50000 events per request")
    report = await run_in_threadpool(ingest, _svc(request).positions, events)
    return {"accepted": report.accepted, "duplicates": report.duplicates, "rejected": report.rejected[:100],
            "rejected_count": len(report.rejected)}


def _time(value: str | None, name: str) -> datetime | None:
    if not value:
        return None
    try:
        from ibn_sina.agent.tools import _parse_time

        return _parse_time(value, name)
    except ToolError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/positions")
def get_positions(request: Request, entity: str | None = None, external_id: str | None = None,
                  since: str | None = None, until: str | None = None,
                  bbox: str | None = Query(None, description="min_lon,min_lat,max_lon,max_lat"),
                  limit: int = Query(200, ge=1, le=5000)) -> dict[str, Any]:
    """Fixes for an entity (matched by MMSI / ICAO24 / registration / IMO) or an external id, newest first."""
    s = _svc(request)
    if not entity and not external_id:
        raise HTTPException(422, "give entity or external_id")
    assets: list[tuple[str | None, str]] = []
    imos: list[str] = []
    name = external_id
    if entity:
        box = Toolbox(s.store, s.retriever, s.entities, s.positions)
        try:
            ent = box.resolve_entity(entity)
        except ToolError as exc:
            raise HTTPException(404, str(exc)) from exc
        from ibn_sina.positions import asset_keys

        name, assets = ent.canonical_name, asset_keys(ent)
        imos = ent.identifiers.get("imo", []) if ent.entity_type == "vessel" else []
    if external_id:
        assets.append((None, external_id))
    box_t = None
    if bbox:
        try:
            parts = tuple(float(x) for x in bbox.split(","))
        except ValueError as exc:
            raise HTTPException(422, "bbox must be four numbers") from exc
        if len(parts) != 4:
            raise HTTPException(422, "bbox must be four numbers")
        box_t = parts
    fixes = s.positions.query(assets, _time(since, "since"), _time(until, "until"), box_t, limit, imos)
    return {"asset": name, "count": len(fixes), "fixes": [f.to_dict() for f in fixes]}


@router.get("/positions/stats")
def position_stats(request: Request) -> dict[str, Any]:
    return _svc(request).positions.stats()


# ------------------------------------------------------------------------------------------------------------
# Phase 5: anomalies detected in the position events, and analysts' verdicts on them.

class FeedbackIn(BaseModel):
    verdict: str = Field(pattern="^(true|false)$")
    note: str = Field(default="", max_length=1000)


@router.get("/anomalies")
def anomalies(request: Request, since: str | None = None, until: str | None = None,
              types: str | None = Query(None, description="comma-separated: dark,position_jump,coordinated_dark,"
                                                          "encounter"),
              bbox: str | None = Query(None, description="min_lon,min_lat,max_lon,max_lat"),
              min_severity: str = Query("low", pattern="^(low|medium|high)$"),
              asset: str | None = Query(None, description="external id (MMSI, ICAO24) or name"),
              limit: int = Query(100, ge=1, le=1000)) -> dict[str, Any]:
    from ibn_sina.anomalies import ANOMALY_TYPES

    wanted = [t.strip() for t in types.split(",") if t.strip()] if types else None
    if wanted and any(t not in ANOMALY_TYPES for t in wanted):
        raise HTTPException(422, f"types must be among {', '.join(ANOMALY_TYPES)}")
    box_t = None
    if bbox:
        try:
            box_t = tuple(float(x) for x in bbox.split(","))
        except ValueError as exc:
            raise HTTPException(422, "bbox must be four numbers") from exc
        if len(box_t) != 4:
            raise HTTPException(422, "bbox must be four numbers")
    found = _svc(request).anomalies.detect(_time(since, "since"), _time(until, "until"), wanted, box_t, min_severity,
                                           asset, limit)
    return {"count": len(found), "anomalies": [a.to_dict() for a in found]}


@router.post("/anomalies/{anomaly_id}/feedback", status_code=204)
def anomaly_feedback(request: Request, anomaly_id: str, body: FeedbackIn) -> None:
    """An analyst marks an anomaly true or false. Ids are stable, so the verdict shows on later detections."""
    if not anomaly_id.isalnum() or len(anomaly_id) > 64:
        raise HTTPException(404, "anomaly not found")
    _svc(request).anomalies.feedback(anomaly_id, body.verdict, body.note)
