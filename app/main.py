"""FastAPI application entrypoint."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .config import Settings, get_settings
from .db import Database
from .auth import ensure_admin_user
from .logging_config import configure_logging
from . import kobo_api, web_ui
from .scheduler import SchedulerService
from .scraper import ScrapeManager

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, *, start_background: bool = True) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)
    settings.ensure_dirs()
    db = Database(settings.db_path)
    db.init_schema()
    bootstrap_admin = ensure_admin_user(db, settings)
    manager = ScrapeManager(settings, db)
    scheduler = SchedulerService(settings, manager)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_background:
            await manager.start()
            scheduler.start()
            log.info("background scraping started (fetch_mode=%s)", settings.fetch_mode)
        else:
            await manager.fetcher.close()
        try:
            yield
        finally:
            scheduler.shutdown()
            if start_background:
                await manager.stop()
            else:
                await manager.fetcher.close()

    app = FastAPI(title="Kobo Sync", debug=settings.debug, lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.bootstrap_admin = bootstrap_admin
    app.state.scrape_manager = manager
    app.state.scheduler_service = scheduler

    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    app.include_router(web_ui.router)
    app.include_router(kobo_api.router)
    return app


_app = None


def __getattr__(name: str):
    """Lazily create the default ASGI app for `uvicorn app.main:app`."""
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(name)
