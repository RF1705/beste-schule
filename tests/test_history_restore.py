"""Regression tests for local history restoration during entity setup (#19)."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from homeassistant.components.calendar import CalendarEvent
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import pytest

from custom_components.beste_schule import calendar, todo


@pytest.mark.asyncio
async def test_todo_restores_history_before_publishing_state(monkeypatch):
    """Early state reads must not replace stored tasks or lose completion flags."""
    now = datetime(2026, 12, 21, 12, tzinfo=ZoneInfo("Europe/Berlin"))
    monkeypatch.setattr(calendar.dt_util, "now", lambda: now)
    old = {
        "key": "old",
        "title": "Past homework",
        "date": (now.date() - timedelta(days=1)).isoformat(),
        "description": None,
    }
    current = {
        "key": "new",
        "title": "New homework",
        "date": now.date(),
        "description": None,
    }
    monkeypatch.setattr(todo, "_homework_entries", lambda *_: [current])
    monkeypatch.setattr(todo, "Store", Mock())
    tasks = []

    def create_task(coro):
        tasks.append(asyncio.create_task(coro))
        return tasks[-1]

    entity = todo.BesteSchuleHomeworkTodoList(
        SimpleNamespace(entry_id="entry"),
        SimpleNamespace(data={}, hass=Mock(), unique_id_prefix=lambda _: "student"),
    )
    entity.hass = SimpleNamespace(async_create_task=create_task)
    stored_history = {"old-uid": old}

    async def load_history():
        # Simulate a state read while the history store is still loading.
        _ = entity.todo_items
        await asyncio.sleep(0)
        return stored_history.copy()

    async def save_history(history):
        stored_history.clear()
        stored_history.update(history)

    entity._store = SimpleNamespace(async_load=AsyncMock(return_value=["old-uid"]))
    entity._history_store = SimpleNamespace(
        async_load=AsyncMock(side_effect=load_history),
        async_save=AsyncMock(side_effect=save_history),
    )
    published = []

    async def publish_state(self):
        published.extend(self.todo_items)
        await asyncio.sleep(0)

    monkeypatch.setattr(CoordinatorEntity, "async_added_to_hass", publish_state)
    await entity.async_added_to_hass()
    await asyncio.gather(*tasks)

    assert {item.uid for item in published} == {"old-uid", todo._uid_from_key("new")}
    assert published[0].status == todo.COMPLETE
    assert stored_history["old-uid"] == old
    assert set(stored_history) == {"old-uid", todo._uid_from_key("new")}
    entity._history_store.async_save.assert_awaited_once()


@pytest.mark.asyncio
async def test_timetable_restores_history_before_publishing_state(monkeypatch):
    """Keep old frozen slots and new snapshots, including early reads by peers."""
    now = datetime(2026, 12, 21, 12, tzinfo=ZoneInfo("Europe/Berlin"))
    monkeypatch.setattr(calendar.dt_util, "now", lambda: now)

    def lesson(name, start):
        return CalendarEvent(
            summary=name, start=start, end=start + timedelta(minutes=45)
        )

    old = lesson("Yesterday", now - timedelta(days=1, hours=2))
    frozen = lesson("Frozen subject", now - timedelta(hours=3))
    changed = lesson("Changed subject", frozen.start)
    new = lesson("New lesson", now - timedelta(hours=2))
    monkeypatch.setattr(
        calendar, "_coordinator_lesson_events", lambda _: [changed, new]
    )
    monkeypatch.setattr(calendar, "Store", Mock())
    coordinator = SimpleNamespace(
        data={},
        hass=Mock(),
        unique_id_prefix=lambda _: "student",
        timetable_history_generation=0,
        timetable_history_saved_generation=0,
        timetable_cache_start=old.start,
    )
    entity = calendar.BesteSchuleTimetableCalendar(
        SimpleNamespace(entry_id="entry"), coordinator
    )
    tasks = []

    def create_task(coro):
        tasks.append(asyncio.create_task(coro))
        return tasks[-1]

    entity.hass = SimpleNamespace(async_create_task=create_task)
    stored_history = {
        calendar._cache_key(event): calendar._event_to_storage(event)
        for event in (old, frozen)
    }

    async def load_history():
        # A peer has already requested today's lessons; an early calendar read
        # must not write the partial cache to disk before restoration.
        _ = entity.event
        await asyncio.sleep(0)
        return stored_history.copy()

    async def save_history(history):
        stored_history.clear()
        stored_history.update(history)

    entity._store = SimpleNamespace(
        async_load=AsyncMock(side_effect=load_history),
        async_save=AsyncMock(side_effect=save_history),
    )
    published = []

    async def publish_state(self):
        _ = self.event
        published.extend(coordinator.timetable_event_cache.values())
        await asyncio.sleep(0)

    monkeypatch.setattr(CoordinatorEntity, "async_added_to_hass", publish_state)
    await entity.async_added_to_hass()
    await asyncio.gather(*tasks)

    assert {event.summary for event in published} == {
        "Yesterday",
        "Frozen subject",
        "New lesson",
    }
    assert stored_history == {
        calendar._cache_key(event): calendar._event_to_storage(event)
        for event in (old, frozen, new)
    }
    entity._store.async_save.assert_awaited_once()
