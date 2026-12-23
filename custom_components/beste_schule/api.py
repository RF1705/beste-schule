"""Small async client for the beste.schule API."""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import re
import time
from typing import Any

from aiohttp import ClientError, ClientResponseError

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

SHARED_DATA_CACHE_SECONDS = 5 * 60
SCHOOL_METADATA_CACHE_SECONDS = 24 * 60 * 60
GRADE_HISTORY_CACHE_SECONDS = 7 * 24 * 60 * 60
GRADE_HISTORY_RETRY_SECONDS = 60 * 60
LOGGER = logging.getLogger(__name__)


class BesteSchuleApiError(Exception):
    """Raised when the beste.schule API request fails."""


class BesteSchuleAuthError(BesteSchuleApiError):
    """Raised when beste.schule rejects the token."""


class BesteSchuleRateLimitError(BesteSchuleApiError):
    """The server asked us to wait before sending more requests."""

    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(
            f"beste.schule rate limited (HTTP 429); retry after {retry_after:.0f} seconds"
        )


def _retry_after(value: str | None) -> float:
    """Parse either Retry-After seconds or an HTTP date."""
    if value:
        try:
            return max(1.0, float(int(value)))
        except ValueError:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=UTC)
                return max(1.0, (date - datetime.now(UTC)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return 60.0


class BesteSchuleApi:
    """Client for read-only beste.schule API calls."""

    def __init__(self, hass: HomeAssistant, api_url: str, token: str) -> None:
        self._session = async_get_clientsession(hass)
        self._api_url = api_url.rstrip("/")
        self._token = token
        self._response_cache: dict[str, tuple[float, Any]] = {}
        self._request_semaphore = asyncio.Semaphore(4)
        # Shared cooldown also protects installations with multiple tokens.
        self._rate_limit = hass.data.setdefault("beste_schule_rate_limit", {})
        self._historical_year_cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._historical_retry_after: dict[str, float] = {}

    def _check_rate_limit(self) -> None:
        remaining = self._rate_limit.get(self._api_url, 0) - time.monotonic()
        if remaining > 0:
            raise BesteSchuleRateLimitError(remaining)

    async def request(
        self,
        route: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Request a route below the configured API URL."""
        url = f"{self._api_url}/{route.lstrip('/')}"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._token}",
        }

        try:
            async with self._request_semaphore:
                self._check_rate_limit()
                response = await self._session.get(url, headers=headers, params=params)
                try:
                    if response.status == 429:
                        wait = _retry_after(response.headers.get("Retry-After"))
                        self._rate_limit[self._api_url] = max(
                            self._rate_limit.get(self._api_url, 0),
                            time.monotonic() + wait,
                        )
                        LOGGER.debug(
                            "beste.schule HTTP 429; cooldown %.0f seconds", wait
                        )
                        raise BesteSchuleRateLimitError(wait)
                    response.raise_for_status()
                    return await response.json()
                finally:
                    response.release()
        except ClientResponseError as err:
            if err.status in (401, 403):
                raise BesteSchuleAuthError(
                    f"beste.schule rejected the token for {route}"
                ) from err
            raise BesteSchuleApiError(
                f"beste.schule returned HTTP {err.status} for {route}"
            ) from err
        except ClientError as err:
            raise BesteSchuleApiError(
                f"Could not request beste.schule route {route}"
            ) from err

    async def validate_token(self) -> Any:
        """Validate that the token can access at least one known read-only route."""
        routes = (
            "students",
            "school",
            "time-tables/current",
        )
        last_error: BesteSchuleApiError | None = None
        saw_auth_error = False

        for route in routes:
            try:
                return await self.request(route)
            except BesteSchuleRateLimitError:
                raise
            except BesteSchuleAuthError as err:
                saw_auth_error = True
                last_error = err
            except BesteSchuleApiError as err:
                last_error = err

        if saw_auth_error:
            raise BesteSchuleAuthError(
                "beste.schule rejected the token"
            ) from last_error
        raise BesteSchuleApiError(
            "Could not validate the beste.schule token"
        ) from last_error

    async def fetch_suggested_name_data(self) -> Any:
        """Fetch optional profile data for a useful Home Assistant device name."""
        routes = (
            "students",
            "children",
            "pupils",
        )

        for route in routes:
            try:
                return await self.request(route)
            except BesteSchuleRateLimitError:
                return None
            except BesteSchuleApiError:
                continue
        return None

    async def fetch_students(self) -> Any:
        """Fetch students available for the token."""
        return await self.request("students")

    async def fetch_overview(
        self,
        student: dict[str, Any] | None = None,
        students: Any | None = None,
    ) -> dict[str, Any]:
        """Fetch the first read-only routes we want to explore."""
        data: dict[str, Any] = {}
        substitution_range_start = dt_util.now().date() - timedelta(days=7)
        substitution_range_end = dt_util.now().date() + timedelta(days=60)
        homework_range_start = dt_util.now().date() - timedelta(days=30)
        homework_range_end = dt_util.now().date() + timedelta(days=90)

        async def resolve_students() -> Any:
            # Reuse the freshly verified setup snapshot only on first refresh.
            # Later polls verify once, before fetching student-specific data.
            if student is not None and student.get("id") is not None:
                current = await self.fetch_students() if students is None else students
                if str(student["id"]) not in _student_ids(current):
                    raise BesteSchuleApiError(
                        "The configured student is not currently exposed by the account"
                    )
                return current
            if _student_count(students) > 0:
                return students
            return await self._request_first_available(("students", None))

        data["students"] = await resolve_students()
        (
            data["school"],
            data["years"],
            data["time_tables_current"],
            data["substitution_days"],
        ) = await asyncio.gather(
            self._request_first_available_cached(
                ("school", None),
                cache_key="school",
                max_age=SCHOOL_METADATA_CACHE_SECONDS,
            ),
            self._request_first_available_cached(
                (("years", {"include": "intervals", "per_page": 250}), ("years", None)),
                cache_key="years",
                max_age=SCHOOL_METADATA_CACHE_SECONDS,
            ),
            self._request_first_available_cached(
                (
                    "time-tables/current",
                    {"include": "lessons.times"},
                ),
                cache_key="time_tables_current",
                max_age=SHARED_DATA_CACHE_SECONDS,
            ),
            self._request_first_available_cached(
                (
                    "substitution-plans/days",
                    {
                        "include": "lessons,subject,teachers,rooms,notes",
                        "filter[range]": (
                            f"{substitution_range_start.isoformat()},"
                            f"{substitution_range_end.isoformat()}"
                        ),
                        "per_page": 250,
                    },
                ),
                cache_key="substitution_days",
                max_age=SHARED_DATA_CACHE_SECONDS,
            ),
        )
        data["multi_student"] = _student_count(data["students"]) > 1
        if student is not None:
            data["selected_student"] = student

        student_id = (
            student.get("id")
            if isinstance(student, dict)
            else _first_student_id(data.get("students"))
        )
        student_filter = (
            {"filter[student]": student_id} if student_id is not None else {}
        )
        year_id = _current_year_id(data.get("years"))
        year_filter = {"filter[year]": year_id} if year_id is not None else {}

        routes = {
            "journal_day_student": (
                "journal/day-student",
                student_filter or None,
            ),
            "grades": (
                (
                    "grades",
                    {
                        **student_filter,
                        **year_filter,
                        "include": "collection",
                        "per_page": 250,
                    },
                ),
                ("grades", {**student_filter, **year_filter} or None),
            ),
            "finalgrades": (
                ("finalgrades", {**student_filter, **year_filter, "per_page": 250}),
                ("finalgrades", {**student_filter, **year_filter} or None),
            ),
        }
        if student_id is not None:
            routes["journal_lessons"] = (
                "journal/lessons",
                {
                    "include": "notes.type",
                    "filter[student]": student_id,
                    "filter[range]": (
                        f"{homework_range_start.isoformat()},"
                        f"{homework_range_end.isoformat()}"
                    ),
                    "per_page": 250,
                },
            )

        data["groups"], route_data = await asyncio.gather(
            self._request_first_available_cached(
                ("groups", {**student_filter, "include": "students", "per_page": 100}),
                cache_key=f"groups:{student_id}",
                max_age=SCHOOL_METADATA_CACHE_SECONDS,
            ),
            self._request_routes(routes),
        )
        data.update(route_data)
        # The compact lessons list supplies homework/exams; legacy endpoints are
        # compatibility fallbacks only. Never fan out after throttling.
        lessons = data.get("journal_lessons")
        if lessons is None or (
            _is_error_response(lessons) and not lessons.get("rate_limited")
        ):
            data["journal_lesson_student"] = await self._request_first_available(
                (
                    (
                        "journal/lesson-student",
                        {
                            **student_filter,
                            "include": "lesson,lesson.day,lesson.subject,notes,notes.type",
                        },
                    ),
                    ("journal/lesson-student", student_filter or None),
                )
            )
            if _is_error_response(data["journal_lesson_student"]) and not data[
                "journal_lesson_student"
            ].get("rate_limited"):
                data["journal_weeks"] = await self._request_first_available(
                    (
                        "journal/weeks",
                        {
                            **student_filter,
                            "include": "days,lessons,subject,room,teacher,group,time",
                        },
                    )
                )
        if not any(
            not _is_error_response(data.get(key))
            for key in ("time_tables_current", *routes)
        ):
            self._check_rate_limit()
            raise BesteSchuleApiError("All beste.schule API requests failed")
        data["grade_years"] = await self._fetch_grade_years(
            data.get("years"),
            student_filter,
            current=data,
        )
        if student is not None:
            _filter_overview_for_student(data, student)
            # Only recheck the account if the grade API did not identify the
            # owner. On 429, keep the setup and verified records, but do not
            # expose ambiguous grade data or retain it in historical caches.
            if student.get("id") is not None and _has_unidentified_grades(data):
                try:
                    current = await self.fetch_students()
                except BesteSchuleRateLimitError:
                    _hide_unidentified_grades(data)
                    for key, (_, cached) in list(self._historical_year_cache.items()):
                        if key[0] == str(student["id"]) and _has_unidentified_grades(
                            cached
                        ):
                            del self._historical_year_cache[key]
                else:
                    if str(student["id"]) not in _student_ids(current):
                        self._response_cache.clear()
                        self._historical_year_cache.clear()
                        self._historical_retry_after.clear()
                        raise BesteSchuleApiError(
                            "The account changed students while refreshing"
                        )
        return data

    async def _fetch_grade_years(
        self,
        years: Any,
        student_filter: dict[str, Any],
        *,
        current: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Batch expired historical years and partition using interval metadata."""
        student_key = str(student_filter.get("filter[student]", "student"))
        year_items = _response_data(years)
        if not isinstance(year_items, list):
            return {}
        current_id = str(_current_year_id(years))
        results = {}
        expired = {}
        now = time.monotonic()
        for year in year_items:
            if not isinstance(year, dict) or year.get("id") is None:
                continue
            year_id = str(year["id"])
            if current is not None and year_id == current_id:
                results[year_id] = {
                    "year": year,
                    "grades": copy.deepcopy(current.get("grades")),
                    "finalgrades": copy.deepcopy(current.get("finalgrades")),
                }
                continue
            cached = self._historical_year_cache.get((student_key, year_id))
            if cached:
                results[year_id] = copy.deepcopy(cached[1])
                if now - cached[0] < GRADE_HISTORY_CACHE_SECONDS:
                    continue
            expired[year_id] = year
        if not expired or now < self._historical_retry_after.get(student_key, 0):
            return results

        async def fetch(ids: list[str]):
            params = {**student_filter, "filter[year]": ",".join(ids), "per_page": 250}
            return await asyncio.gather(
                self._request_paginated(
                    ("grades", {**params, "include": "collection"})
                ),
                self._request_paginated(("finalgrades", params)),
            )

        def save(year_id, grades, finalgrades):
            if not isinstance(_response_data(grades), list) or not isinstance(
                _response_data(finalgrades), list
            ):
                return False
            block = {
                "year": expired[year_id],
                "grades": grades,
                "finalgrades": finalgrades,
            }
            self._historical_year_cache[(student_key, year_id)] = (
                time.monotonic(),
                copy.deepcopy(block),
            )
            results[year_id] = block
            return True

        ids = list(expired)
        if len(ids) == 1:
            ok = save(ids[0], *(await fetch(ids)))
        else:
            mapping = {}
            for year_id, year in expired.items():
                intervals = _response_data(year.get("intervals"))
                if not isinstance(intervals, list):
                    continue
                for interval in intervals:
                    interval_id = (
                        interval.get("id") if isinstance(interval, dict) else interval
                    )
                    if interval_id is not None:
                        mapping[str(interval_id)] = year_id
            ok = False
            if set(mapping.values()) == set(ids):
                grades, finalgrades = await fetch(ids)
                if isinstance(_response_data(grades), list) and isinstance(
                    _response_data(finalgrades), list
                ):
                    buckets = {
                        year_id: {"grades": [], "finalgrades": []} for year_id in ids
                    }
                    unmapped = False
                    for key, response in (
                        ("grades", grades),
                        ("finalgrades", finalgrades),
                    ):
                        for item in _response_data(response):
                            if not isinstance(item, dict):
                                unmapped = True
                                continue
                            collection = item.get("collection")
                            interval_id = item.get("interval_id")
                            if interval_id is None and isinstance(collection, dict):
                                interval_id = collection.get("interval_id")
                            year_id = mapping.get(str(interval_id))
                            if year_id is None:
                                unmapped = True
                            else:
                                buckets[year_id][key].append(item)
                    if not unmapped:
                        ok = all(
                            save(y, {"data": b["grades"]}, {"data": b["finalgrades"]})
                            for y, b in buckets.items()
                        )
                    else:
                        # Older API responses without interval IDs cannot safely be split.
                        mapping = {}
                # A failed batch gets a backoff, not an immediate request storm.
            if set(mapping.values()) != set(ids):
                ok = True
                for year_id in ids:
                    pair = await fetch([year_id])
                    if not save(year_id, *pair):
                        ok = False
                        if any(
                            isinstance(v, dict) and v.get("rate_limited") for v in pair
                        ):
                            break
        if not ok:
            self._historical_retry_after[student_key] = (
                time.monotonic() + GRADE_HISTORY_RETRY_SECONDS
            )
        return results

    async def _request_paginated(self, route_info: Any) -> Any:
        """Fetch all declared pages, never publish a silently truncated list."""
        response = await self._request_first_available(route_info)
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            return response
        meta = response.get("meta")
        if not isinstance(meta, dict):
            return response
        try:
            last = int(meta.get("last_page", 1))
            first = int(meta.get("current_page", 1))
        except (ValueError, TypeError):
            return {"error": "Invalid pagination"}
        if last <= first:
            return response
        routes = (route_info,) if isinstance(route_info[0], str) else route_info
        combined = copy.deepcopy(response)
        for page in range(first + 1, last + 1):
            page_routes = tuple(
                (route, {**(params or {}), "page": page}) for route, params in routes
            )
            part = await self._request_first_available(page_routes)
            if _is_error_response(part):
                return part
            if not isinstance(part, dict) or not isinstance(part.get("data"), list):
                return {"error": "Invalid paginated response"}
            part_meta = part.get("meta")
            if not isinstance(part_meta, dict) or str(
                part_meta.get("current_page")
            ) != str(page):
                return {"error": "API did not return the requested page"}
            combined["data"].extend(part["data"])
        return combined

    async def _request_first_available(
        self,
        route_info: tuple[str, dict[str, Any] | None]
        | tuple[tuple[str, dict[str, Any] | None], ...],
    ) -> Any:
        """Request a route, optionally trying fallback route/parameter pairs."""
        requests = (route_info,) if isinstance(route_info[0], str) else route_info
        last_error: BesteSchuleApiError | None = None
        for request_route, request_params in requests:
            try:
                return await self.request(request_route, params=request_params)
            except BesteSchuleAuthError:
                raise
            except BesteSchuleRateLimitError as err:
                return {"error": str(err), "rate_limited": True}
            except BesteSchuleApiError as err:
                last_error = err

        return {
            "error": str(last_error) if last_error else "Unknown beste.schule API error"
        }

    async def _request_routes(
        self,
        routes: dict[
            str,
            tuple[str, dict[str, Any] | None]
            | tuple[tuple[str, dict[str, Any] | None], ...],
        ],
    ) -> dict[str, Any]:
        """Fetch independent API routes concurrently with the global request limit."""

        async def fetch_route(key: str, route_info: Any) -> tuple[str, Any]:
            if key in ("grades", "finalgrades", "journal_lessons"):
                return key, await self._request_paginated(route_info)
            return key, await self._request_first_available(route_info)

        return dict(
            await asyncio.gather(
                *(fetch_route(key, route_info) for key, route_info in routes.items())
            )
        )

    async def _request_first_available_cached(
        self,
        route_info: tuple[str, dict[str, Any] | None]
        | tuple[tuple[str, dict[str, Any] | None], ...],
        *,
        cache_key: str,
        max_age: float,
    ) -> Any:
        """Return a shared API response while avoiding repeated child requests."""
        cached = self._response_cache.get(cache_key)
        if cached is not None and time.monotonic() - cached[0] < max_age:
            return copy.deepcopy(cached[1])

        response = await self._request_first_available(route_info)
        if not _is_error_response(response):
            self._response_cache[cache_key] = (
                time.monotonic(),
                copy.deepcopy(response),
            )
        return response


def _first_student_id(students: Any) -> int | str | None:
    """Return the first student id from a students API response."""
    if isinstance(students, dict):
        data = students.get("data")
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id") is not None:
                    return item["id"]
        if isinstance(data, dict) and data.get("id") is not None:
            return data["id"]
    if isinstance(students, list):
        for item in students:
            if isinstance(item, dict) and item.get("id") is not None:
                return item["id"]
    return None


def _student_ids(response: Any) -> set[str]:
    """Return explicit student identifiers from the students endpoint."""
    data = _response_data(response)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return set()
    return {
        str(item["id"])
        for item in data
        if isinstance(item, dict) and item.get("id") is not None
    }


def _student_count(students: Any) -> int:
    """Return the number of students in a students API response."""
    if isinstance(students, dict):
        data = students.get("data")
        if isinstance(data, list):
            return len([item for item in data if isinstance(item, dict)])
        if isinstance(data, dict):
            return 1
    if isinstance(students, list):
        return len([item for item in students if isinstance(item, dict)])
    return 0


def _current_year_id(years: Any) -> int | str | None:
    """Return the current or most recently finished school year id."""
    year = _current_year(years)
    if isinstance(year, dict):
        return year.get("id")
    return None


def _current_year(years: Any) -> dict[str, Any] | None:
    """Return the current or most recently finished school year."""
    items = _response_data(years)
    if not isinstance(items, list):
        return None

    today = dt_util.now().date()
    parsed: list[tuple[Any, Any, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _parse_date(item.get("from"))
        end = _parse_date(item.get("to"))
        if start is None or end is None:
            continue
        if start <= today <= end:
            return item
        parsed.append((start, end, item))

    past = [value for value in parsed if value[0] <= today]
    if past:
        return max(past, key=lambda value: value[1])[2]
    if parsed:
        return min(parsed, key=lambda value: value[0])[2]
    return None


def _parse_date(value: Any):
    """Parse a yyyy-mm-dd date value."""
    if not isinstance(value, str):
        return None
    try:
        return dt_util.parse_date(value)
    except (TypeError, ValueError):
        return None


def _grade_blocks(data: dict[str, Any]):
    yield data
    for block in (data.get("grade_years") or {}).values():
        if isinstance(block, dict):
            yield block


def _has_unidentified_grades(data: dict[str, Any]) -> bool:
    return any(
        isinstance(items := _response_data(block.get(key)), list)
        and any(_item_student_id(item) is None for item in items)
        for block in _grade_blocks(data)
        for key in ("grades", "finalgrades")
    )


def _hide_unidentified_grades(data: dict[str, Any]) -> None:
    for block in _grade_blocks(data):
        for key in ("grades", "finalgrades"):
            items = _response_data(block.get(key))
            if isinstance(items, list) and any(
                _item_student_id(item) is None for item in items
            ):
                block[key] = {
                    "error": "Student ownership could not be verified during rate limit",
                    "rate_limited": True,
                }


def _filter_overview_for_student(data: dict[str, Any], student: dict[str, Any]) -> None:
    """Keep only data that belongs to the selected student where the API returns mixed data."""
    student_context = _student_context_with_groups(student, data.get("groups"))
    _filter_timetable(data.get("time_tables_current"), student_context)
    _filter_substitution_days(data.get("substitution_days"), student_context)
    _filter_journal_weeks(data.get("journal_weeks"), student_context)
    for key in (
        "journal_lesson_student",
        "journal_day_student",
        "grades",
        "finalgrades",
    ):
        if key in ("grades", "finalgrades") and _only_other_students(
            data.get(key), student_context
        ):
            data[key] = {"error": "API returned records for a different student"}
        else:
            _filter_data_list(data.get(key), student_context)
    grade_years = data.get("grade_years")
    if isinstance(grade_years, dict):
        for year_data in grade_years.values():
            if not isinstance(year_data, dict):
                continue
            for key in ("grades", "finalgrades"):
                if _only_other_students(year_data.get(key), student_context):
                    year_data[key] = {
                        "error": "API returned records for a different student"
                    }
                else:
                    _filter_data_list(year_data.get(key), student_context)


def _only_other_students(value: Any, student: dict[str, Any]) -> bool:
    """Detect an explicitly mismatched nonempty result, not a genuine empty list."""
    items = _response_data(value)
    if not isinstance(items, list):
        return False
    ids = {_item_student_id(item) for item in items}
    return bool(ids) and None not in ids and str(student.get("id")) not in ids


def _student_context_with_groups(
    student: dict[str, Any],
    groups_response: Any,
) -> dict[str, Any]:
    """Return student data enriched with groups from the groups API."""
    context = dict(student)
    existing = student.get("meta_groups")
    groups = [
        group
        for group in _response_data(groups_response) or []
        if isinstance(group, dict)
    ]
    if isinstance(existing, list):
        groups = [*existing, *groups]

    unique_groups: dict[str, dict[str, Any]] = {}
    for group in groups:
        key = str(group.get("id") or group.get("local_id") or group.get("name"))
        unique_groups[key] = group
    context["meta_groups"] = list(unique_groups.values())
    return context


def _filter_timetable(value: Any, student: dict[str, Any]) -> None:
    """Filter timetable lessons by the student's class/group."""
    body = _response_data(value)
    if not isinstance(body, dict) or not isinstance(body.get("lessons"), list):
        return
    body["lessons"] = [
        item for item in body["lessons"] if _item_matches_student_context(item, student)
    ]


def _filter_substitution_days(value: Any, student: dict[str, Any]) -> None:
    """Filter substitution lessons by the student's class/group."""
    days = _response_data(value)
    if not isinstance(days, list):
        return
    for day in days:
        if not isinstance(day, dict) or not isinstance(day.get("lessons"), list):
            continue
        day["lessons"] = [
            item
            for item in day["lessons"]
            if _item_matches_student_context(item, student)
        ]


def _filter_journal_weeks(value: Any, student: dict[str, Any]) -> None:
    """Filter nested journal week lesson lists by the student's class/group."""
    weeks = _response_data(value)
    if not isinstance(weeks, list):
        return
    for week in weeks:
        _filter_nested_lesson_lists(week, student)


def _filter_nested_lesson_lists(value: Any, student: dict[str, Any]) -> None:
    """Filter any nested key named lessons in-place."""
    if isinstance(value, dict):
        lessons = value.get("lessons")
        if isinstance(lessons, list):
            value["lessons"] = [
                item for item in lessons if _item_matches_student_context(item, student)
            ]
        for nested in value.values():
            _filter_nested_lesson_lists(nested, student)
    elif isinstance(value, list):
        for item in value:
            _filter_nested_lesson_lists(item, student)


def _filter_data_list(value: Any, student: dict[str, Any]) -> None:
    """Filter a top-level data list by student id when items carry student details."""
    items = _response_data(value)
    if not isinstance(items, list):
        return
    known = [item for item in items if _item_student_id(item) is not None]
    if not known:
        return
    student_id = str(student.get("id"))
    items[:] = [item for item in items if _item_student_id(item) == student_id]


def _response_data(value: Any) -> Any:
    """Return the data payload for common API response shapes."""
    if isinstance(value, dict) and "data" in value:
        return value["data"]
    return value


def _is_error_response(value: Any) -> bool:
    """Return whether an optional endpoint contains a captured API error."""
    return isinstance(value, dict) and isinstance(value.get("error"), str)


def _item_matches_student_context(item: Any, student: dict[str, Any]) -> bool:
    """Return whether an item belongs to the selected student or has no useful context."""
    item_student_id = _item_student_id(item)
    if item_student_id is not None:
        return item_student_id == str(student.get("id"))

    group_values = _student_group_values(student)
    item_groups = _item_group_values(item)
    if item_groups:
        return bool(group_values & item_groups) or _matches_student_subgroup(
            group_values,
            item_groups,
        )
    return True


def _matches_student_subgroup(
    student_groups: set[str],
    item_groups: set[str],
) -> bool:
    """Return whether a subject group belongs to the student's main class."""
    class_signatures = {
        match.groups()
        for value in student_groups
        if (match := re.fullmatch(r"(\d+)\s*([a-z])", value))
    }
    if not class_signatures:
        return False

    for value in item_groups:
        compact = re.sub(r"[^a-z0-9]", "", value)
        for year, class_letter in class_signatures:
            if compact.startswith(year) and compact.endswith(class_letter):
                return True
    return False


def _item_student_id(value: Any) -> str | None:
    """Return a nested student id if present."""
    if isinstance(value, dict):
        student = value.get("student")
        if isinstance(student, dict) and student.get("id") is not None:
            return str(student["id"])
        if value.get("student_id") is not None:
            return str(value["student_id"])
        for nested in value.values():
            found = _item_student_id(nested)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _item_student_id(item)
            if found is not None:
                return found
    return None


def _student_group_values(student: dict[str, Any]) -> set[str]:
    """Return ids and names for the student's groups/classes."""
    values: set[str] = set()
    groups = student.get("meta_groups")
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict):
                values.update(_group_values(group))
    return values


def _item_group_values(value: Any) -> set[str]:
    """Return nested group ids and names from an item."""
    values: set[str] = set()
    if isinstance(value, dict):
        group = value.get("group")
        if isinstance(group, dict):
            values.update(_group_values(group))
        groups = value.get("groups")
        if isinstance(groups, list):
            for item in groups:
                if isinstance(item, dict):
                    values.update(_group_values(item))
        for nested in value.values():
            if isinstance(nested, (dict, list)):
                values.update(_item_group_values(nested))
    elif isinstance(value, list):
        for item in value:
            values.update(_item_group_values(item))
    return values


def _group_values(group: dict[str, Any]) -> set[str]:
    """Return stable comparable values for a group relation."""
    values: set[str] = set()
    for key in ("id", "local_id", "name"):
        value = group.get(key)
        if value is not None:
            values.add(str(value).strip().lower())
    return {value for value in values if value}
