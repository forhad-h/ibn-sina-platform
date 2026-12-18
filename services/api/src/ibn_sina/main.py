"""FastAPI application: the Ibn Sina orchestration service."""

from __future__ import annotations

from contextlib import asynccontextmanager
from importlib import resources

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from ibn_sina import __version__
from ibn_sina.api.routes import router
from ibn_sina.config import Settings, get_settings
from ibn_sina.services import Services, build_services


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = services is None
        app.state.services = services or build_services(settings or get_settings())
        try:
            yield
        finally:
            if owned:
                app.state.services.close()

    app = FastAPI(title="Ibn Sina", version=__version__, lifespan=lifespan,
                  description="Document Q&A with citations (Phase 1 of the Ibn Sina platform).")
    app.include_router(router)

    index_html = resources.files("ibn_sina.web").joinpath("index.html").read_text()

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index() -> str:
        return index_html

    return app


app = create_app()
