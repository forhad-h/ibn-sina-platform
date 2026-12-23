"""Phase 6 endpoints: start a multi-agent course-of-action analysis, follow it live, and review it."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ibn_sina.api.routes import _svc
from ibn_sina.workflows import WorkflowNotFound, WorkflowStateError

router = APIRouter(prefix="/api/workflows")
FINAL = {"awaiting_review", "finalized", "rejected", "failed"}


class StartIn(BaseModel):
    question: str = Field(min_length=3, max_length=2000)


class CoaEdit(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    summary: str | None = Field(default=None, max_length=2000)
    actions: list[str] | None = Field(default=None, max_length=20)


class ReviewIn(BaseModel):
    action: str = Field(default="finalize", pattern="^(finalize|reject)$")
    decisions: dict[str, str] = Field(default_factory=dict)
    edits: dict[str, CoaEdit] = Field(default_factory=dict)
    note: str = Field(default="", max_length=2000)
    reviewer: str = Field(default="analyst", min_length=1, max_length=120)
    classification: str | None = None


def _get(request: Request, run_id: str) -> dict[str, Any]:
    try:
        return _svc(request).workflows.get(run_id)
    except WorkflowNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "workflow not found") from exc


@router.post("", status_code=202)
def start(request: Request, body: StartIn) -> dict[str, Any]:
    """Start a course-of-action analysis. It runs in the background; follow it with /events or /stream."""
    try:
        return _svc(request).workflows.start(body.question)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("")
def runs(request: Request, limit: int = Query(50, ge=1, le=200)) -> list[dict[str, Any]]:
    return _svc(request).workflows.list(limit)


@router.get("/{run_id}")
def run(request: Request, run_id: str) -> dict[str, Any]:
    return _get(request, run_id)


@router.get("/{run_id}/events")
def events(request: Request, run_id: str, after: int = Query(0, ge=0)) -> list[dict[str, Any]]:
    _get(request, run_id)
    return _svc(request).workflows.events(run_id, after)


@router.get("/{run_id}/stream")
def stream(request: Request, run_id: str, after: int = Query(0, ge=0)) -> StreamingResponse:
    """Server-sent events: one ``event: step`` per workflow event, then ``event: status`` once the run stops
    (awaiting review, finalized, rejected or failed)."""
    _get(request, run_id)
    wf = _svc(request).workflows

    def gen() -> Iterator[str]:
        seen, deadline = after, time.monotonic() + 600
        while time.monotonic() < deadline:
            for e in wf.events(run_id, seen):
                seen = e["seq"]
                yield f"event: step\ndata: {json.dumps(e, default=str)}\n\n"
            current = wf.get(run_id)["status"]
            if current in FINAL and not wf.events(run_id, seen):
                yield f"event: status\ndata: {json.dumps({'status': current})}\n\n"
                return
            time.sleep(0.3)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/{run_id}/review")
def review(request: Request, run_id: str, body: ReviewIn) -> dict[str, Any]:
    """The human checkpoint: approve or reject each course of action (edits allowed), then finalize (publish a
    signed briefing of the approved ones) or reject the whole analysis."""
    _get(request, run_id)
    try:
        return _svc(request).workflows.review(
            run_id, body.decisions, {k: v.model_dump(exclude_none=True) for k, v in body.edits.items()},
            body.note, body.action, body.reviewer, body.classification)
    except WorkflowStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
