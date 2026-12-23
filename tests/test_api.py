"""Tests for beste.schule API error, cache, and concurrency handling."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.beste_schule.api import (
    BesteSchuleApi,
    BesteSchuleApiError,
    BesteSchuleAuthError,
    BesteSchuleRateLimitError,
    _retry_after,
    _is_error_response,
)


@pytest.mark.asyncio
async def test_first_available_propagates_auth_error() -> None:
    """Authentication failures must reach the config entry coordinator."""
    api = object.__new__(BesteSchuleApi)
    api.request = AsyncMock(side_effect=BesteSchuleAuthError("invalid token"))

    with pytest.raises(BesteSchuleAuthError):
        await api._request_first_available(("school", None))


@pytest.mark.asyncio
async def test_optional_endpoint_returns_error_response() -> None:
    """An unavailable optional endpoint retains a useful error payload."""
    api = object.__new__(BesteSchuleApi)
    api.request = AsyncMock(side_effect=BesteSchuleApiError("offline"))

    response = await api._request_first_available(("school", None))

    assert _is_error_response(response)
    assert response == {"error": "offline"}


@pytest.mark.asyncio
async def test_shared_response_cache_returns_independent_copies() -> None:
    """Filtering one child's data must not mutate another child's cached response."""
    api = object.__new__(BesteSchuleApi)
    api._response_cache = {}
    api._request_first_available = AsyncMock(
        return_value={"data": [{"id": 1}, {"id": 2}]}
    )

    first = await api._request_first_available_cached(
        ("students", None),
        cache_key="students",
        max_age=60,
    )
    first["data"].pop()
    second = await api._request_first_available_cached(
        ("students", None),
        cache_key="students",
        max_age=60,
    )

    assert second == {"data": [{"id": 1}, {"id": 2}]}
    api._request_first_available.assert_awaited_once_with(("students", None))


@pytest.mark.asyncio
async def test_independent_routes_start_concurrently() -> None:
    """Independent endpoints should not wait for one another."""
    api = object.__new__(BesteSchuleApi)
    started = {"first": asyncio.Event(), "second": asyncio.Event()}
    release = asyncio.Event()

    async def request_route(route_info):
        route = route_info[0]
        started[route].set()
        await release.wait()
        return {"route": route}

    api._request_first_available = request_route
    task = asyncio.create_task(
        api._request_routes(
            {
                "a": ("first", None),
                "b": ("second", None),
            }
        )
    )
    await asyncio.wait_for(
        asyncio.gather(*(event.wait() for event in started.values())),
        timeout=1,
    )
    release.set()

    assert await task == {
        "a": {"route": "first"},
        "b": {"route": "second"},
    }


@pytest.mark.asyncio
async def test_finalgrade_detail_propagates_auth_error() -> None:
    """Detail requests must also trigger Home Assistant's reauthentication flow."""
    api = object.__new__(BesteSchuleApi)
    api._finalgrade_detail_cache = {}
    api.request = AsyncMock(side_effect=BesteSchuleAuthError("invalid token"))

    with pytest.raises(BesteSchuleAuthError):
        await api._fetch_finalgrade_details([{"id": 42}])


@pytest.mark.asyncio
async def test_fetch_overview_requests_timetable_lesson_times() -> None:
    """The current timetable must explicitly include per-lesson times."""
    api = object.__new__(BesteSchuleApi)
    api._response_cache = {}
    api._request_first_available_cached = AsyncMock(return_value={"data": []})
    api._request_routes = AsyncMock(return_value={})
    api._fetch_finalgrade_details = AsyncMock(return_value={})
    api._fetch_grade_years = AsyncMock(return_value={})

    await api.fetch_overview(students={"data": [{"id": 1}]})

    assert any(
        args[0] == ("time-tables/current", {"include": "lessons.times"})
        and kwargs.get("cache_key") == "time_tables_current"
        for args, kwargs in api._request_first_available_cached.call_args_list
    )


@pytest.mark.asyncio
async def test_selected_student_cannot_silently_change() -> None:
    api = object.__new__(BesteSchuleApi)
    api.fetch_students = AsyncMock(return_value={"data": [{"id": 2}]})
    api._request_first_available_cached = AsyncMock()
    with pytest.raises(BesteSchuleApiError, match="configured student"):
        await api.fetch_overview(student={"id": 1})
    api._request_first_available_cached.assert_not_called()


def test_grade_response_for_only_another_student_is_not_an_empty_grade_list() -> None:
    from custom_components.beste_schule.api import _filter_overview_for_student

    data = {"grades": {"data": [{"student_id": 2, "value": "2"}]}}
    _filter_overview_for_student(data, {"id": 1})
    assert _is_error_response(data["grades"])


@pytest.mark.asyncio
async def test_rate_limit_blocks_requests_until_retry_after(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    from custom_components.beste_schule import api as api_module

    now = [100.0]
    monkeypatch.setattr(api_module.time, "monotonic", lambda: now[0])
    api = object.__new__(BesteSchuleApi)
    api._api_url = "https://example.test/api"
    api._token = "test"
    api._rate_limit = {}
    api._request_semaphore = asyncio.Semaphore(4)
    limited = SimpleNamespace(
        status=429, headers={"Retry-After": "120"}, release=Mock()
    )
    ok = SimpleNamespace(
        status=200,
        raise_for_status=Mock(),
        json=AsyncMock(return_value={"data": []}),
        release=Mock(),
    )
    api._session = SimpleNamespace(get=AsyncMock(side_effect=[limited, ok]))
    with pytest.raises(BesteSchuleRateLimitError, match="120 seconds"):
        await api.request("students")
    with pytest.raises(BesteSchuleRateLimitError):
        await api.request("school")
    assert api._session.get.await_count == 1
    now[0] = 220.0
    assert await api.request("students") == {"data": []}
    limited.release.assert_called_once()
    ok.release.assert_called_once()


@pytest.mark.asyncio
async def test_rate_limit_does_not_try_fallback_routes() -> None:
    api = object.__new__(BesteSchuleApi)
    api.request = AsyncMock(side_effect=BesteSchuleRateLimitError(60))
    result = await api._request_first_available((("grades", {}), ("grades", None)))
    assert result["rate_limited"] is True
    api.request.assert_awaited_once()


def test_retry_after_seconds_and_invalid_header() -> None:
    assert _retry_after("120") == 120
    assert _retry_after(None) == 60
    assert _retry_after("invalid") == 60


@pytest.mark.asyncio
async def test_setup_snapshot_avoids_redundant_student_requests() -> None:
    api = object.__new__(BesteSchuleApi)
    api.fetch_students = AsyncMock()
    api._request_first_available_cached = AsyncMock(return_value={"data": []})
    api._request_routes = AsyncMock(return_value={"grades": {"data": []}})
    api._fetch_finalgrade_details = AsyncMock(return_value={})
    api._fetch_grade_years = AsyncMock(return_value={})
    student = {"id": 1}
    data = await api.fetch_overview(student, {"data": [student]})
    assert data["selected_student"] == student
    api.fetch_students.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_reuses_completed_years_and_current_data(monkeypatch) -> None:
    from custom_components.beste_schule import api as api_module

    monkeypatch.setattr(api_module, "_current_year_id", lambda years: 2)
    api = object.__new__(BesteSchuleApi)
    api._historical_year_cache = {}
    api._request_first_available = AsyncMock(return_value={"data": []})
    api._fetch_finalgrade_details = AsyncMock(return_value={})
    years = {"data": [{"id": 1}, {"id": 2}]}
    current = {
        "grades": {"data": [{"value": "62"}]},
        "finalgrades": {"data": []},
        "finalgrade_details": {},
    }
    first = await api._fetch_grade_years(years, {"filter[student]": 1}, current=current)
    assert first["2"]["grades"] == current["grades"]
    assert api._request_first_available.await_count == 2
    second = await api._fetch_grade_years(
        years, {"filter[student]": 1}, current=current
    )
    assert first == second
    assert api._request_first_available.await_count == 2


@pytest.mark.asyncio
async def test_rate_limited_postcheck_keeps_setup_but_hides_unverified_grades() -> None:
    api = object.__new__(BesteSchuleApi)
    api._historical_year_cache = {}
    api.fetch_students = AsyncMock(side_effect=BesteSchuleRateLimitError(60))
    api._request_first_available_cached = AsyncMock(return_value={"data": []})
    api._request_routes = AsyncMock(
        return_value={
            "grades": {"data": [{"value": "2"}]},
            "finalgrades": {"data": [{"student_id": 1, "value_calc": "2"}]},
        }
    )
    api._fetch_finalgrade_details = AsyncMock(return_value={})
    api._fetch_grade_years = AsyncMock(return_value={})
    student = {"id": 1}
    data = await api.fetch_overview(student, {"data": [student]})
    assert data["selected_student"] == student
    assert data["grades"]["rate_limited"]
    assert data["finalgrades"]["data"][0]["student_id"] == 1
    api.fetch_students.assert_awaited_once()
