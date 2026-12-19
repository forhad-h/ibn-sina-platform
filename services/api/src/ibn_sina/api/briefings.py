"""Phase 4 endpoints: briefings, their files, verification and schedules."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field, model_validator

from ibn_sina.api.routes import _check_uuid, _svc
from ibn_sina.briefing.generator import NotCovered
from ibn_sina.briefing.models import BriefingRequest
from ibn_sina.briefing.render import PdfUnavailable
from ibn_sina.briefing.service import BriefingNotFound
from ibn_sina.briefing.templates import TEMPLATES, parse_request
from ibn_sina.models import BriefingRecord, ScheduleRecord

router = APIRouter(prefix="/api")


class BriefingIn(BaseModel):
    """Either ``request`` ("Brief me on GNSS spoofing for the next 30 days") or ``topic`` and options.
    Explicit fields override what the sentence implies."""

    request: str | None = Field(default=None, max_length=1000)
    topic: str | None = Field(default=None, max_length=500)
    template: str | None = None
    horizon_days: int | None = Field(default=None, ge=1, le=3660)
    document_ids: list[str] | None = None
    classification: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=300)
    as_of: date | None = None

    @model_validator(mode="after")
    def _one_of(self) -> BriefingIn:
        if not (self.request or "").strip() and not (self.topic or "").strip():
            raise ValueError("give either request or topic")
        return self

    def to_request(self) -> BriefingRequest:
        base = parse_request(self.request) if (self.request or "").strip() else BriefingRequest(topic=self.topic or "")
        for name in ("topic", "template", "horizon_days", "document_ids", "classification", "title", "as_of"):
            value = getattr(self, name)
            if value is not None and value != "":
                setattr(base, name, value)
        return base


class BriefingSummary(BaseModel):
    id: str
    title: str
    topic: str
    classification: str
    template: str
    format: str
    generated_by_model: str
    statements: int
    sources: int
    gaps: list[str]
    sha256: str | None
    signed: bool
    schedule_id: str | None
    latency_ms: int | None
    created_at: datetime

    @classmethod
    def of(cls, r: BriefingRecord) -> BriefingSummary:
        content = r.content
        sections = content.get("sections", [])
        return cls(
            id=r.id, title=r.title, topic=r.topic, classification=r.classification, template=r.template,
            format=r.format, generated_by_model=r.generated_by_model,
            statements=sum(len(s.get("statements", [])) for s in sections),
            sources=len(content.get("sources", [])), gaps=[s["title"] for s in sections if s.get("gap")],
            sha256=r.sha256, signed=r.signature is not None, schedule_id=r.schedule_id, latency_ms=r.latency_ms,
            created_at=r.created_at,
        )


class BriefingOut(BriefingSummary):
    request: dict[str, Any]
    content: dict[str, Any]
    signature: dict[str, Any] | None

    @classmethod
    def of(cls, r: BriefingRecord) -> BriefingOut:
        return cls(**BriefingSummary.of(r).model_dump(), request=r.request, content=r.content,
                   signature=r.signature)


class ScheduleIn(BaseModel):
    name: str = Field(default="", max_length=200)
    cron: str = Field(min_length=1, max_length=100)
    briefing: BriefingIn
    enabled: bool = True


class SchedulePatch(BaseModel):
    enabled: bool


class ScheduleOut(BaseModel):
    id: str
    name: str
    cron: str
    request: dict[str, Any]
    enabled: bool
    next_run_at: datetime
    last_run_at: datetime | None
    last_briefing_id: str | None
    last_error: str | None
    created_at: datetime

    @classmethod
    def of(cls, s: ScheduleRecord) -> ScheduleOut:
        return cls(id=s.id, name=s.name, cron=s.cron, request=s.request, enabled=s.enabled,
                   next_run_at=s.next_run_at, last_run_at=s.last_run_at, last_briefing_id=s.last_briefing_id,
                   last_error=s.last_error, created_at=s.created_at)


def _record(request: Request, briefing_id: str) -> BriefingRecord:
    _check_uuid(briefing_id, "briefing")
    try:
        return _svc(request).briefings.get(briefing_id)
    except BriefingNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "briefing not found") from exc


@router.get("/briefing-templates")
def briefing_templates() -> list[dict[str, Any]]:
    return [{"key": t.key, "name": t.name, "description": t.description,
             "sections": [s.title for s in t.sections], "deferred": list(t.deferred)} for t in TEMPLATES.values()]


@router.post("/briefings", response_model=BriefingOut, status_code=status.HTTP_201_CREATED)
def create_briefing(request: Request, body: BriefingIn) -> BriefingOut:
    try:
        record = _svc(request).briefings.create(body.to_request())
    except NotCovered as exc:
        raise HTTPException(422, str(exc)) from exc
    except PdfUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return BriefingOut.of(record)


@router.get("/briefings", response_model=list[BriefingSummary])
def list_briefings(request: Request, limit: int = 100) -> list[BriefingSummary]:
    return [BriefingSummary.of(r) for r in _svc(request).briefings.list(max(1, min(limit, 500)))]


@router.get("/briefings/{briefing_id}", response_model=BriefingOut)
def get_briefing(request: Request, briefing_id: str) -> BriefingOut:
    return BriefingOut.of(_record(request, briefing_id))


@router.delete("/briefings/{briefing_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_briefing(request: Request, briefing_id: str) -> None:
    record = _record(request, briefing_id)
    _svc(request).briefings.delete(record.id)


def _filename(record: BriefingRecord, ext: str) -> str:
    stem = "".join(c if c.isalnum() else "-" for c in record.topic.lower()).strip("-")[:60] or "briefing"
    return f"briefing-{stem}-{record.id[:8]}.{ext}"


@router.get("/briefings/{briefing_id}/file")
def briefing_file(request: Request, briefing_id: str) -> Response:
    """The signed file exactly as generated (PDF, or HTML where PDF rendering is unavailable)."""
    record = _record(request, briefing_id)
    try:
        data = _svc(request).briefings.file(record)
    except BriefingNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "the briefing's file is missing") from exc
    media = "application/pdf" if record.format == "pdf" else "text/html; charset=utf-8"
    return Response(data, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{_filename(record, record.format)}"',
        "X-Content-SHA256": record.sha256 or ""})


@router.get("/briefings/{briefing_id}/html", response_class=HTMLResponse)
def briefing_html(request: Request, briefing_id: str) -> str:
    return _svc(request).briefings.html(_record(request, briefing_id))


@router.get("/briefings/{briefing_id}/markdown", response_class=PlainTextResponse)
def briefing_markdown(request: Request, briefing_id: str) -> PlainTextResponse:
    record = _record(request, briefing_id)
    return PlainTextResponse(_svc(request).briefings.markdown(record), media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f'inline; filename="{_filename(record, "md")}"'})


@router.post("/briefings/verify")
async def verify_briefing(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    s = _svc(request)
    limit = s.settings.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"File is larger than {s.settings.max_upload_mb} MB.")
    # pyHanko's validator runs its own event loop, so it must not run on the server's loop.
    return (await run_in_threadpool(s.briefings.verify, data)).to_dict()


@router.get("/briefing-schedules", response_model=list[ScheduleOut])
def list_schedules(request: Request) -> list[ScheduleOut]:
    return [ScheduleOut.of(x) for x in _svc(request).store.list_schedules()]


@router.post("/briefing-schedules", response_model=ScheduleOut, status_code=status.HTTP_201_CREATED)
def create_schedule(request: Request, body: ScheduleIn) -> ScheduleOut:
    try:
        schedule = _svc(request).briefings.add_schedule(body.name, body.cron, body.briefing.to_request(),
                                                       body.enabled)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return ScheduleOut.of(schedule)


@router.patch("/briefing-schedules/{schedule_id}", response_model=ScheduleOut)
def update_schedule(request: Request, schedule_id: str, body: SchedulePatch) -> ScheduleOut:
    _check_uuid(schedule_id, "schedule")
    try:
        return ScheduleOut.of(_svc(request).briefings.set_schedule_enabled(schedule_id, body.enabled))
    except BriefingNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found") from exc


@router.delete("/briefing-schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_schedule(request: Request, schedule_id: str) -> None:
    _check_uuid(schedule_id, "schedule")
    if not _svc(request).store.delete_schedule(schedule_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found")


@router.post("/briefing-schedules/{schedule_id}/run", response_model=BriefingOut)
def run_schedule(request: Request, schedule_id: str) -> BriefingOut:
    """Generate the schedule's briefing now, without moving its next run."""
    _check_uuid(schedule_id, "schedule")
    s = _svc(request)
    schedule = s.store.get_schedule(schedule_id)
    if schedule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found")
    record = s.briefings.run_schedule(schedule)
    if record is None:
        refreshed = s.store.get_schedule(schedule_id)
        raise HTTPException(422, (refreshed.last_error if refreshed else None) or "the briefing failed")
    return BriefingOut.of(record)
