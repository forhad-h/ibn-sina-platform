"""Briefing lifecycle: generate, render, sign, store, re-render, verify, and run schedules."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from ibn_sina.briefing import render
from ibn_sina.briefing.artifacts import ArtifactStore
from ibn_sina.briefing.cron import Cron
from ibn_sina.briefing.generator import BriefingGenerator
from ibn_sina.briefing.models import Briefing, BriefingRequest
from ibn_sina.briefing.signing import BriefingSigner, VerifyResult
from ibn_sina.models import BriefingRecord, ScheduleRecord, new_id
from ibn_sina.security import current as current_principal
from ibn_sina.store import Store

log = logging.getLogger(__name__)


class BriefingNotFound(LookupError):
    pass


@dataclass
class Verification:
    """What POST /api/briefings/verify reports about an uploaded file."""

    sha256: str
    registered: bool  # the exact bytes match a briefing this deployment produced
    briefing_id: str | None
    title: str | None
    created_at: str | None
    signature: VerifyResult

    @property
    def authentic(self) -> bool:
        return self.registered or self.signature.authentic

    def to_dict(self) -> dict:
        return {"sha256": self.sha256, "registered": self.registered, "briefing_id": self.briefing_id,
                "title": self.title, "created_at": self.created_at, "authentic": self.authentic,
                "signature": self.signature.to_dict()}


class BriefingService:
    def __init__(self, store: Store, generator: BriefingGenerator, artifacts: ArtifactStore,
                 signer: BriefingSigner | None, *, watermark: bool = True, pdf: bool | None = None) -> None:
        self.store = store
        self.generator = generator
        self.artifacts = artifacts
        self.signer = signer
        self.watermark = watermark
        self.pdf = render.pdf_available() if pdf is None else pdf
        self.audit = None

    # Creating ------------------------------------------------------------------
    def create(self, request: BriefingRequest, *, schedule_id: str | None = None) -> BriefingRecord:
        from ibn_sina import telemetry

        started = time.perf_counter()
        with telemetry.span("briefing.generate", **{"ibn_sina.briefing.scheduled": schedule_id is not None,
                                                    "ibn_sina.briefing.format": getattr(request, "format", None)}) as s:
            briefing = self.generator.generate(request)
            s.set_attribute("ibn_sina.briefing.sections", len(getattr(briefing, "sections", []) or []))
            record = self.publish(briefing, request, schedule_id=schedule_id, started=started)
        telemetry.count("ibn_sina.briefings", "Briefings generated",
                        {"ibn_sina.briefing.scheduled": schedule_id is not None})
        return record

    def publish(self, briefing: Briefing, request: BriefingRequest, *, schedule_id: str | None = None,
                started: float | None = None) -> BriefingRecord:
        """Render, sign and store a briefing that is already written (by the generator, or by a workflow)."""
        started = time.perf_counter() if started is None else started
        signature = None
        if self.pdf:
            pdf = render.render_pdf(self._html(briefing, request.classification, signed=self.signer is not None))
            if self.signer is not None:
                pdf, info = self.signer.sign(pdf)
                signature = info.to_dict()
            data, fmt = pdf, "pdf"
        else:
            data, fmt = self._html(briefing, request.classification).encode(), "html"
        created = datetime.fromisoformat(briefing.created_at)
        key = self.artifacts.save(briefing.id, created, data, fmt)
        record = BriefingRecord(
            id=briefing.id, title=briefing.title, topic=briefing.topic, classification=briefing.classification,
            template=briefing.template, format=fmt, generated_by_model=briefing.model_id,
            request=request.to_dict(), content=briefing.to_dict(), sources=briefing.cited_document_ids(),
            file_path=key, sha256=hashlib.sha256(data).hexdigest(), signature=signature,
            schedule_id=schedule_id, latency_ms=int((time.perf_counter() - started) * 1000), created_at=created,
        )
        try:
            stored = self.store.add_briefing(record)
        except Exception:
            self.artifacts.delete(key)
            raise
        if self.audit is not None:
            self.audit.record("ai.briefing", stored.id, "ok", {
                "sha256": stored.sha256, "classification": stored.classification, "model": stored.generated_by_model,
                "documents": stored.sources, "signed": signature is not None, "schedule_id": schedule_id})
        return stored

    # Reading -------------------------------------------------------------------
    def get(self, briefing_id: str) -> BriefingRecord:
        record = self.store.get_briefing(briefing_id)
        if record is None or not current_principal().sees(record.classification):
            raise BriefingNotFound(briefing_id)
        return record

    def list(self, limit: int = 100) -> list[BriefingRecord]:
        p = current_principal()
        return [r for r in self.store.list_briefings(limit) if p.sees(r.classification)]

    def delete(self, briefing_id: str) -> None:
        record = self.get(briefing_id)
        self.store.delete_briefing(briefing_id)
        if record.file_path:
            self.artifacts.delete(record.file_path)

    def briefing(self, record: BriefingRecord) -> Briefing:
        return Briefing.from_dict(record.content)

    def html(self, record: BriefingRecord) -> str:
        return self._html(self.briefing(record), record.request.get("classification"),
                          signed=record.signature is not None, watermark=False)

    def markdown(self, record: BriefingRecord) -> str:
        return render.render_markdown(self.briefing(record))

    def file(self, record: BriefingRecord) -> bytes:
        """The stored file exactly as produced (the bytes the SHA-256 and signature cover)."""
        if not record.file_path:
            raise BriefingNotFound(record.id)
        try:
            return self.artifacts.load(record.file_path)
        except FileNotFoundError as exc:
            raise BriefingNotFound(record.id) from exc

    def verify(self, data: bytes) -> Verification:
        digest = hashlib.sha256(data).hexdigest()
        record = self.store.find_briefing_by_sha256(digest)
        if self.signer is not None and data.startswith(b"%PDF"):
            signature = self.signer.verify(data)
        else:
            signature = VerifyResult(signed=False, detail="not a signed PDF")
        return Verification(
            sha256=digest, registered=record is not None, briefing_id=record.id if record else None,
            title=record.title if record else None,
            created_at=record.created_at.isoformat() if record else None, signature=signature,
        )

    def _html(self, b: Briefing, requested: str | None, *, signed: bool = False, watermark: bool | None = None) -> str:
        return render.render_html(b, requested_classification=requested, signed=signed,
                                  watermark=self.watermark if watermark is None else watermark)

    # Schedules -----------------------------------------------------------------
    def add_schedule(self, name: str, cron: str, request: BriefingRequest, enabled: bool = True,
                     now: datetime | None = None) -> ScheduleRecord:
        parsed = Cron.parse(cron)
        self.generator.check_request(request)
        now = now or datetime.now(UTC)
        return self.store.add_schedule(ScheduleRecord(
            id=new_id(), name=name.strip() or request.topic, cron=parsed.expression,
            request={**request.to_dict(), "as_of": None}, next_run_at=parsed.next_after(now), enabled=enabled,
        ))

    def set_schedule_enabled(self, schedule_id: str, enabled: bool, now: datetime | None = None) -> ScheduleRecord:
        schedule = self.store.get_schedule(schedule_id)
        if schedule is None:
            raise BriefingNotFound(schedule_id)
        next_run = Cron.parse(schedule.cron).next_after(now or datetime.now(UTC)) if enabled else None
        updated = self.store.update_schedule(schedule_id, enabled=enabled, next_run_at=next_run)
        assert updated is not None
        return updated

    def run_schedule(self, schedule: ScheduleRecord, now: datetime | None = None) -> BriefingRecord | None:
        """Generate one briefing for a schedule and record the outcome on it. Errors are recorded, not raised."""
        ran_at = now or datetime.now(UTC)
        try:
            request = BriefingRequest.from_dict({**schedule.request, "as_of": None})
            record = self.create(request, schedule_id=schedule.id)
        except Exception as exc:  # noqa: BLE001 - a failing schedule must not stop the others
            log.warning("scheduled briefing %s failed: %s", schedule.name, exc)
            self.store.record_schedule_run(schedule.id, ran_at, None, str(exc)[:500])
            return None
        self.store.record_schedule_run(schedule.id, ran_at, record.id, None)
        return record

    def run_due(self, now: datetime | None = None) -> list[BriefingRecord | None]:
        now = now or datetime.now(UTC)
        due = self.store.claim_due_schedules(now, lambda s, t: Cron.parse(s.cron).next_after(t))
        return [self.run_schedule(s, now) for s in due]
