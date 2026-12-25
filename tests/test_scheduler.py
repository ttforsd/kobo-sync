from __future__ import annotations

import asyncio

from app.config import Settings
from app.scheduler import SchedulerService


class RecordingManager:
    def __init__(self, books: list[str]) -> None:
        self.books = books
        self.scheduled: set[str] = set()
        self.calls = 0

    def enqueue_active_books(self) -> list[str]:
        self.calls += 1
        accepted = [book_id for book_id in self.books if book_id not in self.scheduled]
        self.scheduled.update(accepted)
        return accepted

    def is_scheduled(self, book_id: str) -> bool:
        return book_id in self.scheduled


def test_scheduled_refresh_does_not_start_another_cycle_while_previous_is_active(tmp_path):
    settings = Settings(data_dir=tmp_path, fetch_mode="http")
    manager = RecordingManager(["a", "b"])
    service = SchedulerService(settings, manager)  # type: ignore[arg-type]

    asyncio.run(service._refresh())
    assert manager.calls == 1
    assert service._refresh_cycle == {"a", "b"}

    # One book is still pending/running (even if the other already finished):
    # a new tick must not append any of the active books again.
    manager.scheduled = {"b"}
    asyncio.run(service._refresh())
    assert manager.calls == 1
    assert manager.scheduled == {"b"}

    # Once the whole wave is finished, the next tick opens a fresh cycle.
    manager.scheduled.clear()
    asyncio.run(service._refresh())
    assert manager.calls == 2
    assert service._refresh_cycle == {"a", "b"}
