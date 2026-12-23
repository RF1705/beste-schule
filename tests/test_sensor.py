"""Tests for safe grade formula evaluation."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from homeassistant.components.calendar import CalendarEvent
import pytest

from custom_components.beste_schule import sensor
from custom_components.beste_schule.sensor import (
    _evaluate_formula,
    _grade_year_history,
    _timetable_card_meta_days,
    _timetable_card_rows,
)


def test_evaluate_formula_uses_case_insensitive_variables() -> None:
    """API formula variables should work regardless of their casing."""
    assert _evaluate_formula("So_sum / So_count", {"so_sum": 7, "so_count": 2}) == 3.5


def test_evaluate_formula_rejects_calls() -> None:
    """API formulas must not execute arbitrary Python calls."""
    with pytest.raises(ValueError, match="Unsupported calculation rule"):
        _evaluate_formula("abs(-1)", {})


def test_empty_timetable_card_result_is_cached(monkeypatch) -> None:
    """An empty week must not regenerate its timetable on every state read."""
    now = datetime(2026, 7, 19, 12, tzinfo=ZoneInfo("Europe/Berlin"))
    coordinator = SimpleNamespace(
        data_revision=3,
        timetable_card_cache={(3, now.date(), 1): []},
    )
    generate = Mock(side_effect=AssertionError("cache miss"))
    monkeypatch.setattr(sensor.dt_util, "now", lambda: now)
    monkeypatch.setattr(sensor, "_coordinator_lesson_events", generate)

    assert _timetable_card_rows(coordinator, 0) == []
    generate.assert_not_called()


def test_grade_history_uses_fresh_value_for_current_year(monkeypatch) -> None:
    """The cached history must not make the current school year look stale."""
    now = datetime(2026, 8, 9, 12, tzinfo=ZoneInfo("Europe/Berlin"))
    monkeypatch.setattr(sensor.dt_util, "now", lambda: now)
    data = {
        "years": {
            "data": [
                {
                    "id": 7,
                    "name": "Schuljahr 2026/27",
                    "from": "2026-08-01",
                    "to": "2027-07-31",
                }
            ]
        },
        "finalgrades": {"data": [{"subject": "Mathematik", "value_calc": 2.0}]},
        "grade_years": {
            "7": {
                "year": {"id": 7, "name": "Schuljahr 2026/27"},
                "finalgrades": {"data": [{"subject": "Mathematik", "value_calc": 3.0}]},
            }
        },
    }

    assert _grade_year_history(data, "Mathematik") == {"2026/27": 2.0}


def test_timetable_card_fallback_groups_matching_times(monkeypatch) -> None:
    """Fallback rows with the same lesson time must share one card row."""
    now = datetime(2026, 8, 17, 7, tzinfo=ZoneInfo("Europe/Berlin"))
    monday = now.replace(hour=9, minute=50)
    tuesday = monday + timedelta(days=1)
    events = [
        CalendarEvent(
            summary="Musik",
            start=monday,
            end=monday + timedelta(minutes=45),
        ),
        CalendarEvent(
            summary="Deutsch",
            start=tuesday,
            end=tuesday + timedelta(minutes=45),
        ),
    ]
    coordinator = SimpleNamespace(
        data={},
        data_revision=1,
        timetable_card_cache={},
    )
    monkeypatch.setattr(sensor.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        sensor,
        "_coordinator_lesson_events",
        lambda *args, **kwargs: events,
    )

    rows = _timetable_card_rows(coordinator, 0)

    assert len(rows) == 1
    assert rows[0]["Mo"] == "Musik"
    assert rows[0]["Di"] == "Deutsch"


def test_timetable_card_explicit_offset_keeps_current_week_on_weekend(
    monkeypatch,
) -> None:
    """Explicit card navigation must use literal week offsets on weekends."""
    now = datetime(2026, 9, 27, 12, tzinfo=ZoneInfo("Europe/Berlin"))
    monkeypatch.setattr(sensor.dt_util, "now", lambda: now)

    assert _timetable_card_meta_days(0) == [
        "20260928",
        "20260929",
        "20260930",
        "20261001",
        "20261002",
    ]
    assert _timetable_card_meta_days(
        0,
        auto_advance_weekend=False,
    ) == [
        "20260921",
        "20260922",
        "20260923",
        "20260924",
        "20260925",
    ]
    assert _timetable_card_meta_days(
        1,
        auto_advance_weekend=False,
    ) == [
        "20260928",
        "20260929",
        "20260930",
        "20261001",
        "20261002",
    ]


def test_timetable_card_rows_include_modern_time_key(monkeypatch) -> None:
    """Rows should support both legacy Stunde and modern time keys."""
    now = datetime(2026, 9, 21, 7, tzinfo=ZoneInfo("Europe/Berlin"))
    event = CalendarEvent(
        summary="Mathematik",
        start=now.replace(hour=8, minute=0),
        end=now.replace(hour=8, minute=45),
    )
    coordinator = SimpleNamespace(
        data={},
        data_revision=1,
        timetable_card_cache={},
    )
    monkeypatch.setattr(sensor.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        sensor,
        "_coordinator_lesson_events",
        lambda *args, **kwargs: [event],
    )

    rows = _timetable_card_rows(
        coordinator,
        0,
        auto_advance_weekend=False,
    )

    assert rows[0]["Stunde"] == "08:00-08:45"
    assert rows[0]["time"] == "08:00-08:45"


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"value": "2+"}, "2+"),
        ({"value": "3-"}, "3-"),
        ({"value": " 1 - "}, "1-"),
        ({"value": "4"}, "4"),
        ({"value": 2}, "2"),
        ({"value": 2, "tendency": "+"}, "2+"),
        ({"value": {"value": "5", "tendency": "-"}}, "5-"),
        ({"value": 2.5}, None),
        ({"value": "sehr gut"}, None),
        ({}, None),
    ],
)
def test_grade_text_keeps_tendency(item, expected) -> None:
    """Grade texts keep the +/- tendency shown in beste.schule."""
    assert sensor._grade_text(item) == expected


def test_grade_tendency_does_not_change_values() -> None:
    """Tendencies are display-only; numeric values stay whole grades."""
    data = {
        "grades": [
            {"value": "2+", "subject": {"name": "Mathe"}, "collection": {"type": "KA"}},
            {"value": "3-", "subject": {"name": "Mathe"}, "collection": {"type": "LK"}},
        ]
    }
    assert sensor._subject_grade_values(data, "Mathe") == ([2.0], [3.0])
    assert sensor._subject_grade_texts(data, "Mathe") == (["2+"], ["3-"])


@pytest.mark.parametrize(
    "value",
    ["60 %", "95", 60, 95, "1 von 10", True, "7", {"value": "92%", "name": "2"}],
)
def test_grade_parser_rejects_non_grades(value) -> None:
    assert sensor._parse_grade(value) is None
    assert sensor._grade_text({"value": value}) is None


@pytest.mark.parametrize(
    "value,expected", [("2+", 2.0), (" 3 - ", 3.0), (2.5, 2.5), ("2,5", 2.5), (6, 6.0)]
)
def test_valid_grade_parser(value, expected) -> None:
    assert sensor._parse_grade(value) == expected


def test_percentage_subject_does_not_publish_false_average() -> None:
    data = {
        "grades": [
            {"value": "60%", "subject": "Sport"},
            {"value": "95%", "subject": "Sport"},
        ],
        "finalgrades": [{"subject": "Sport", "value_calc": 5}],
    }
    assert sensor._grade_subjects(data) == ["Sport"]
    assert sensor._subject_grade_value(data, "Sport") is None
    assert sensor._subject_grade_values(data, "Sport") == ([], [])
    assert sensor._formula_average(data, "Sport") == (None, None, {})
    assert sensor._unsupported_grades(data, "Sport") == ["60%", "95%"]
    assert sensor._parse_percent("60%") == 60
    assert sensor._parse_percent("95 %") == 95


def test_grade_fingerprint_detects_new_equal_and_backdated_grade() -> None:
    first = {"id": 1, "value": "2", "subject": "Sport", "date": "2026-11-03"}
    second = {**first, "id": 2, "date": "2026-09-01"}
    original = sensor._grade_fingerprint({"grades": [first]})
    changed = sensor._grade_fingerprint({"grades": [first, second]})
    assert original != changed
    assert changed == sensor._grade_fingerprint(
        {"grades": {"data": [second, {**first, "acknowledged": True}]}}
    )
    assert original != sensor._grade_fingerprint(
        {"grades": [{**first, "grade_tendency": "+"}]}
    )
    assert sensor._grade_fingerprint({"grades": {"error": "offline"}}) is None
    assert sensor._grade_fingerprint({"grades": []}) is not None


def test_percent_mode_accepts_small_plain_values_and_ignores_text() -> None:
    values = ["62", 4, "0", "100%", "bestanden", "-", "101", "6,5"]
    data = {"grades": [{"subject": "Sport", "value": v} for v in values]}
    attrs = sensor._percentage_attributes(data, "Sport")
    assert attrs["percentages"] == [62, 4, 0, 100, 6.5]
    assert attrs["percent_average_unweighted"] == 34.5
    assert attrs["unsupported_grades"] == ["bestanden", "-", "101"]
    assert sensor._parse_percent("4") is None


def test_percent_year_selection_preserves_previous_grades(monkeypatch) -> None:
    year = {"id": 2, "name": "Schuljahr 2026/27"}
    monkeypatch.setattr(sensor, "_current_school_year", lambda data: year)
    data = {
        "grades": [{"subject": "Sport", "value": "4"}],
        "grade_years": {
            "1": {
                "year": {"id": 1, "name": "2025/26"},
                "finalgrades": [{"subject": "Sport", "value_calc": "2"}],
            },
            "2": {
                "year": year,
                "finalgrades": [{"subject": "Sport", "value_calc": "4"}],
            },
        },
    }
    assert sensor._configured_percent_year(data, {"percent_school_years": ["2026/27"]})
    assert sensor._grade_year_history(data, "Sport", ["2026/27"]) == {"2025/26": 2.0}


def test_percent_sensor_does_not_change_traditional_sensor_units(monkeypatch) -> None:
    from types import SimpleNamespace

    year = {"name": "2026/27"}
    monkeypatch.setattr(sensor, "_current_school_year", lambda data: year)
    data = {
        "grades": [
            {"subject": "Sport", "value": "4"},
            {"subject": "Sport", "value": "62"},
        ]
    }
    coordinator = SimpleNamespace(data=data, unique_id_prefix=lambda entry: entry)
    entry = SimpleNamespace(
        entry_id="test", options={"percent_school_years": ["2026/27"]}
    )
    grade = sensor.BesteSchuleGradeAverageSensor(entry, coordinator, "Sport")
    percent = sensor.BesteSchulePercentageSensor(entry, coordinator, "Sport")
    assert grade.native_value is None
    assert grade.native_unit_of_measurement is None
    assert grade.extra_state_attributes["percentages"] == [4.0, 62.0]
    assert percent.native_value == 33.0
    assert percent.native_unit_of_measurement == "%"
    assert grade.unique_id != percent.unique_id


def _traditional_grade_data(*values) -> dict:
    return {
        "grades": [
            {"subject": "Mathe", "value": value, "collection": {"type": "So"}}
            for value in values
        ],
        "finalgrades": {"data": []},
    }


def test_text_assessments_do_not_block_traditional_average() -> None:
    data = _traditional_grade_data("4", "3", "-", "bestanden", {"value": "–"})
    assert sensor._unsupported_grades(data, "Mathe") == []
    assert sensor._subject_grade_value(data, "Mathe") == 3.5


@pytest.mark.parametrize("value", ["62", "1 von 10", "60%", {"value": "7"}, True])
def test_ambiguous_values_still_block_traditional_average(value) -> None:
    data = _traditional_grade_data("4", "3", "-", value)
    assert sensor._unsupported_grades(data, "Mathe") == [value]
    assert sensor._subject_grade_value(data, "Mathe") is None


@pytest.mark.parametrize("response", [None, {"error": "HTTP 429"}, {"data": None}])
def test_wait_for_finalgrade_list_before_using_local_formula(response) -> None:
    data = _traditional_grade_data("4", "3")
    data["finalgrades"] = response
    coordinator = SimpleNamespace(data=data, unique_id_prefix=lambda entry: entry)
    entry = SimpleNamespace(entry_id="test", options={})
    grade = sensor.BesteSchuleGradeAverageSensor(entry, coordinator, "Mathe")

    assert grade.native_value is None
    assert grade.extra_state_attributes["calculation_rule_source"] == "pending"
    data["finalgrades"] = {
        "data": [
            {
                "subject": "Mathe",
                "calculation_for": "student",
                "calculation_rule": "0.5*So_sum/So_count+0.5*Ka_sum/Ka_count",
            }
        ]
    }
    assert grade.native_value is None
    assert grade.extra_state_attributes["calculation_rule_source"] == "api"


def test_finalgrade_list_error_blocks_fallback_but_not_other_successes() -> None:
    data = _traditional_grade_data("4", "3")
    data["finalgrades"] = {"error": "HTTP 429"}
    assert sensor._subject_grade_value(data, "Mathe") is None
    data["finalgrades"] = [{"id": 42, "subject": "Sport"}]
    assert sensor._subject_grade_value(data, "Mathe") == 3.5


def test_successful_rule_lookup_without_rule_allows_fallback() -> None:
    data = _traditional_grade_data("4", "3")
    data["finalgrades"] = [{"id": 42, "subject": "Mathe"}]
    assert sensor._subject_grade_value(data, "Mathe") == 3.5


def test_direct_api_average_remains_authoritative() -> None:
    data = _traditional_grade_data("4", "3")
    data["finalgrades"] = [{"id": 42, "subject": "Mathe", "value_calc": "3"}]
    assert sensor._subject_grade_value(data, "Mathe") == 3.0


def test_student_rule_from_list_ignores_teacher_rules():
    data = _traditional_grade_data("4", "3")
    data["finalgrades"] = {
        "data": [
            {
                "id": 42,
                "subject": "Mathe",
                "interval_id": 1,
                "calculation_for": "student",
                "calculation_rule": "So_sum/So_count",
            },
            {
                "id": 43,
                "subject": "Mathe",
                "interval_id": 2,
                "calculation_for": "teacher",
                "calculation_rule": "1",
            },
            {
                "id": 44,
                "subject": "Mathe",
                "interval_id": 3,
                "calculation_for": "teacher",
            },
        ]
    }
    assert sensor._subject_calculation_rule(data, "Mathe") == "So_sum/So_count"
    assert sensor._subject_grade_value(data, "Mathe") == 3.5
