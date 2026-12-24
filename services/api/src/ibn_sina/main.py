"""FastAPI application: the Ibn Sina orchestration service."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from importlib import resources

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from ibn_sina import __version__, telemetry
from ibn_sina.api.agent import router as agent_router
from ibn_sina.api.briefings import router as briefing_router
from ibn_sina.api.entities import router as entity_router
from ibn_sina.api.routes import router
from ibn_sina.api.workflows import router as workflow_router
from ibn_sina.briefing.scheduler import BriefingScheduler
from ibn_sina.config import Settings, get_settings
from ibn_sina.security.middleware import SecurityMiddleware
from ibn_sina.services import Services, build_services
from ibn_sina.telemetry_middleware import TelemetryMiddleware

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = services is None
        app.state.services = services or build_services(settings or get_settings())
        started_telemetry = None
        if telemetry.running() is None:
            ts = telemetry.settings_from_env(service_name="ibn-sina-api", service_version=__version__)
            if ts.exporter != "none":
                started_telemetry = telemetry.start_telemetry(ts)
        s = app.state.services
        log.info("Ibn Sina %s started: store %s, model %s, auth %s", __version__, s.settings.store, s.llm.name,
                 s.settings.auth)
        scheduler = None
        if app.state.services.settings.scheduler_enabled:
            scheduler = BriefingScheduler(app.state.services.briefings,
                                          app.state.services.settings.scheduler_interval_seconds)
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.stop()
            if owned:
                app.state.services.close()
            if started_telemetry is not None:
                telemetry.stop_telemetry()

    app = FastAPI(title="Ibn Sina", version=__version__, lifespan=lifespan,
                  description="Document Q&A with citations, automated intelligence briefings and an entity graph.")
    app.add_middleware(SecurityMiddleware, get_services=lambda scope: getattr(scope["app"].state, "services", None))
    app.add_middleware(TelemetryMiddleware)  # outermost: times the whole request, refusals included
    app.include_router(router)
    app.include_router(briefing_router)
    app.include_router(entity_router)
    app.include_router(agent_router)
    app.include_router(workflow_router)

    index_html = resources.files("ibn_sina.web").joinpath("index.html").read_text()

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index() -> str:
        return index_html

    return app


app = create_app()
