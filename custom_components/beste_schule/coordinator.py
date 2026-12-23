"""Data coordinator for beste.schule."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    BesteSchuleApi,
    BesteSchuleApiError,
    BesteSchuleAuthError,
    BesteSchuleRateLimitError,
    has_pending_finalgrade_details,
)
from .const import DOMAIN
from .entity import student_id_from_data

LOGGER = logging.getLogger(__name__)


class BesteSchuleDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate beste.schule data updates."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: BesteSchuleApi,
        student: dict[str, Any] | None = None,
        students: Any | None = None,
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=15),
        )
        self.api = api
        self._refresh_lock = asyncio.Lock()
        self._cancel_detail_retry: Callable[[], None] | None = None
        self._detail_retry_stopped = False
        self._detail_retry_enabled = False
        self.student = student
        self.students = students
        self.student_id = (
            str(student["id"])
            if isinstance(student, dict) and student.get("id") is not None
            else "student"
        )
        self._student_id_resolved = False
        self.data_revision = 0
        self.timetable_generated_cache: dict[
            bool, tuple[tuple[int, Any], list[Any]]
        ] = {}
        self.timetable_card_cache: dict[tuple[int, Any, int], list[dict[str, Any]]] = {}
        self.timetable_card_week_offset: int | None = None
        self.timetable_history_generation = 0
        self.timetable_history_saved_generation = 0
        self.lesson_boundary_manager: Any | None = None

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from beste.schule."""
        async with self._refresh_lock:
            return await self._fetch_overview()

    async def _fetch_overview(self) -> dict[str, Any]:
        try:
            data = await self.api.fetch_overview(self.student, self.students)
            self.students = None
        except BesteSchuleAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except BesteSchuleApiError as err:
            raise UpdateFailed(str(err)) from err
        if not self._student_id_resolved:
            self.student_id = student_id_from_data(data)
            self._student_id_resolved = True
        data["identifier_student_id"] = self.student_id
        self.data_revision += 1
        self.timetable_generated_cache.clear()
        self.timetable_card_cache.clear()
        return data

    @callback
    def _async_refresh_finished(self) -> None:
        """Arrange a targeted retry after a normal refresh."""
        self._schedule_detail_retry()

    @callback
    def async_start_detail_retries(self) -> None:
        """Enable retries only once all config-entry platforms are set up."""
        self._detail_retry_enabled = True
        self._schedule_detail_retry()

    @callback
    def _schedule_detail_retry(self) -> None:
        if self._cancel_detail_retry is not None:
            self._cancel_detail_retry()
            self._cancel_detail_retry = None
        if (
            self._detail_retry_stopped
            or not self._detail_retry_enabled
            or not self.last_update_success
            or not self.student
            or self.student.get("id") is None
            or not isinstance(self.data, dict)
            or not has_pending_finalgrade_details(self.data)
        ):
            return
        self._cancel_detail_retry = async_call_later(
            self.hass, self.api.rate_limit_retry_delay, self._async_retry_details
        )

    async def _async_retry_details(self, _now: datetime) -> None:
        """Retry missing details without resetting the normal polling interval."""
        self._cancel_detail_retry = None
        async with self._refresh_lock:
            if self._cancel_detail_retry is not None:
                # A normal refresh already scheduled a newer retry.
                return
            if (
                self._detail_retry_stopped
                or not self.last_update_success
                or not self.student
                or not has_pending_finalgrade_details(self.data)
            ):
                return
            try:
                updated = await self.api.retry_finalgrade_details(
                    self.data, self.student
                )
            except BesteSchuleRateLimitError:
                self._schedule_detail_retry()
                return
            except BesteSchuleApiError:
                # The next normal refresh handles authentication and ownership.
                LOGGER.debug("Targeted finalgrade detail retry interrupted")
                return
            if self._detail_retry_stopped:
                return
            if updated != self.data:
                self.data = updated
                self.async_update_listeners()
            self._schedule_detail_retry()

    async def async_shutdown(self) -> None:
        """Cancel pending detail retries together with normal coordinator polling."""
        self._detail_retry_stopped = True
        if self._cancel_detail_retry is not None:
            self._cancel_detail_retry()
            self._cancel_detail_retry = None
        await super().async_shutdown()

    def unique_id_prefix(self, entry_id: str) -> str:
        """Return the entity unique id prefix for this child."""
        return f"{entry_id}_{self.student_id}"


def coordinators_for_entry(
    hass: HomeAssistant,
    entry_id: str,
) -> list[BesteSchuleDataUpdateCoordinator]:
    """Return all child coordinators for a config entry."""
    value = hass.data[DOMAIN][entry_id]
    if isinstance(value, list):
        return value
    return [value]
