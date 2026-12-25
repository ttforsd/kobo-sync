"""APScheduler wiring for periodic novel refreshes."""

from __future__ import annotations

import logging
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from .config import Settings
from .scraper import ScrapeManager

log = logging.getLogger(__name__)
JOB_ID = "novel-refresh"
INTERVAL_META_KEY = "check_interval_minutes"
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 10080  # one week


class SchedulerService:
    def __init__(self, settings: Settings, manager: ScrapeManager) -> None:
        self.settings = settings
        self.manager = manager
        self.scheduler = AsyncIOScheduler(timezone="UTC")
        # IDs accepted by the current scheduled refresh wave.  The wave stays
        # open until every book in it has finished so a slow backlog cannot be
        # re-appended tick after tick.
        self._refresh_cycle: set[str] = set()

    def interval_minutes(self) -> int:
        """Effective global refresh interval: DB setting, else env/default."""
        raw = self.manager.db.get_meta(INTERVAL_META_KEY)
        try:
            minutes = int(raw) if raw is not None else int(self.settings.check_interval_minutes)
        except (TypeError, ValueError):
            minutes = int(self.settings.check_interval_minutes)
        return max(MIN_INTERVAL_MINUTES, minutes)

    def start(self) -> None:
        self.scheduler.add_job(
            self._refresh,
            trigger=IntervalTrigger(minutes=self.interval_minutes()),
            id=JOB_ID,
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        self.scheduler.start()

    def apply_interval(self, minutes: int) -> None:
        """Reschedule the running job after the global interval was persisted."""
        if self.scheduler.running and self.scheduler.get_job(JOB_ID) is not None:
            self.scheduler.modify_job(JOB_ID, trigger=IntervalTrigger(minutes=minutes))

    async def _refresh(self) -> None:
        active = [book_id for book_id in self._refresh_cycle if self.manager.is_scheduled(book_id)]
        if active:
            log.info(
                "scheduled novel refresh skipped: previous cycle still has %d pending/running book(s)",
                len(active),
            )
            return
        self._refresh_cycle = set()
        enqueued = self.manager.enqueue_active_books()
        self._refresh_cycle = set(enqueued)
        log.info("scheduled novel refresh: enqueued %d active book(s)", len(enqueued))

    def next_run_time(self) -> datetime | None:
        job = self.scheduler.get_job(JOB_ID)
        return getattr(job, "next_run_time", None) if job else None

    def shutdown(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:
            pass
