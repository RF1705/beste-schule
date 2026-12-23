"""Sensors for beste.schule."""

from __future__ import annotations

import ast
import hashlib
import json
import math
from datetime import timedelta
import operator
import re
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .calendar import (
    DATE_KEYS,
    TIMETABLE_CACHE_DAYS,
    _absence_text,
    _cached_lesson_events,
    _coordinator_lesson_events,
    _find_value,
    _iter_values,
    _parse_date,
    _period_time_map,
)
from .const import (
    CONF_PERCENT_SCHOOL_YEARS,
    CONF_SHOW_GRADE_TENDENCY,
    DEFAULT_OPTIONS,
    DOMAIN,
)
from .coordinator import BesteSchuleDataUpdateCoordinator, coordinators_for_entry
from .entity import besteschule_device_info, student_data_from_data
from .presence import lesson_boundary_manager

CLASSWORK_MARKERS = (
    "ka",
    "klassenarbeit",
    "klassenarbeiten",
    "arbeit",
    "testat",
    "schulaufgabe",
    "klausur",
)

SUBJECT_ICON_RULES = (
    (("technik/computer", "informatik", "computer", "tc"), "mdi:desktop-classic"),
    (("mathematik", "mathe", "ma"), "mdi:calculator"),
    (("deutsch", "german", "de"), "mdi:book-open-page-variant"),
    (("englisch", "english", "en"), "mdi:translate"),
    (("französisch", "franzoesisch", "french", "fr"), "mdi:translate"),
    (("spanisch", "spanish"), "mdi:translate"),
    (("latein", "latin"), "mdi:script-text"),
    (("biologie", "bio"), "mdi:dna"),
    (("chemie",), "mdi:flask"),
    (("physik",), "mdi:atom"),
    (("geographie", "geografie", "geo", "erdkunde"), "mdi:earth"),
    (("geschichte",), "mdi:history"),
    (("ethik", "philosophie"), "mdi:scale-balance"),
    (("religion", "evangelisch", "katholisch"), "mdi:church"),
    (("sport",), "mdi:run"),
    (("kunst",), "mdi:palette"),
    (("musik",), "mdi:music"),
    (("wirtschaft", "recht"), "mdi:briefcase-outline"),
    (("gemeinschaftskunde", "sozialkunde", "politik"), "mdi:account-group"),
    (("astronomie",), "mdi:telescope"),
)

FORMULA_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up beste.schule sensors."""
    entities: list[SensorEntity] = []
    for coordinator in coordinators_for_entry(hass, entry.entry_id):
        known_subjects = set(_grade_subjects(coordinator.data))
        entities.extend(
            [
                BesteSchuleSickDaysSensor(entry, coordinator),
                BesteSchuleClassSensor(entry, coordinator),
                BesteSchuleSchoolYearSensor(entry, coordinator),
                BesteSchuleGradeFingerprintSensor(entry, coordinator),
                BesteSchuleTimetableCardSensor(entry, coordinator),
                BesteSchuleLessonSensor(entry, coordinator, "current_lesson"),
                BesteSchuleLessonSensor(entry, coordinator, "next_lesson"),
                *[
                    BesteSchuleGradeAverageSensor(entry, coordinator, subject)
                    for subject in sorted(known_subjects)
                ],
                *[
                    BesteSchulePercentageSensor(entry, coordinator, subject)
                    for subject in sorted(known_subjects)
                    if entry.options.get(CONF_PERCENT_SCHOOL_YEARS)
                ],
            ]
        )

        @callback
        def add_new_grade_sensors(
            coordinator: BesteSchuleDataUpdateCoordinator = coordinator,
            known_subjects: set[str] = known_subjects,
        ) -> None:
            """Create sensors for subjects that appear after initial setup."""
            new_subjects = set(_grade_subjects(coordinator.data)) - known_subjects
            if not new_subjects:
                return
            known_subjects.update(new_subjects)
            async_add_entities(
                [
                    BesteSchuleGradeAverageSensor(entry, coordinator, subject)
                    for subject in sorted(new_subjects)
                ]
                + [
                    BesteSchulePercentageSensor(entry, coordinator, subject)
                    for subject in sorted(new_subjects)
                    if entry.options.get(CONF_PERCENT_SCHOOL_YEARS)
                ]
            )

        entry.async_on_unload(coordinator.async_add_listener(add_new_grade_sensors))
    async_add_entities(entities)


def _data_list(value: Any) -> list[Any]:
    """Return a data list from common API response shapes."""
    if isinstance(value, dict) and isinstance(value.get("data"), list):
        return value["data"]
    if isinstance(value, list):
        return value
    return []


def _text_value(value: Any) -> str | None:
    """Return a readable text from common relation shapes."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("name", "shortName", "short_name", "title", "value"):
            text = _text_value(value.get(key))
            if text:
                return text
    return None


def _subject_name(grade: dict[str, Any]) -> str | None:
    """Return the subject name for a grade item."""
    return _text_value(grade.get("subject")) or _text_value(grade.get("subject_name"))


def _parse_grade(value: Any) -> float | None:
    """Parse only complete school grades on the 1–6 scale."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if 1 <= value <= 6 else None
    if isinstance(value, dict):
        for key in ("value", "grade", "name"):
            if key in value and value[key] is not None:
                return _parse_grade(value[key])
        return None
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"([1-6](?:[,.]\d+)?)\s*[+-]?", value.strip())
    if not match:
        return None
    number = float(match.group(1).replace(",", "."))
    return number if 1 <= number <= 6 else None


def _grade_text(item: Any) -> str | None:
    """Return a valid grade with its display-only tendency."""
    if not isinstance(item, dict):
        return None
    value = item.get("value")
    number = _parse_grade(value)
    if number is None or not number.is_integer():
        return None
    tendency = item.get("grade_tendency") or item.get("tendency")
    while isinstance(value, dict):
        tendency = tendency or value.get("grade_tendency") or value.get("tendency")
        value = next(
            (value[k] for k in ("value", "grade", "name") if value.get(k) is not None),
            None,
        )
    if isinstance(value, str) and value.strip().endswith(("+", "-")):
        tendency = value.strip()[-1]
    return f"{int(number)}{tendency if tendency in ('+', '-') else ''}"


def _is_text_assessment(value: Any) -> bool:
    """Distinguish non-numeric assessments from ambiguous numeric grades."""
    if isinstance(value, dict):
        for key in ("value", "grade", "name"):
            if value.get(key) is not None:
                return _is_text_assessment(value[key])
        return False
    return isinstance(value, str) and not re.search(r"[\d%]", value)


def _unsupported_grades(data: dict[str, Any], subject: str) -> list[Any]:
    """Return nonempty values not safely readable as traditional grades."""
    return [
        item["value"]
        for item in _data_list(data.get("grades"))
        if isinstance(item, dict)
        and _subject_name(item) == subject
        and item.get("value") not in (None, "")
        and _parse_grade(item["value"]) is None
        and not _is_text_assessment(item["value"])
    ]


def _parse_percent(value: Any, *, allow_plain: bool = False) -> float | None:
    """Recognize explicit percentage values without assuming a grading scale."""
    if isinstance(value, dict):
        for key in ("value", "grade", "name"):
            if value.get(key) is not None:
                return _parse_percent(value[key], allow_plain=allow_plain)
        return None
    if allow_plain and isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if 0 <= value <= 100 else None
    if not isinstance(value, str):
        return None
    pattern = r"(\d+(?:[,.]\d+)?)\s*%?" if allow_plain else r"(\d+(?:[,.]\d+)?)\s*%"
    match = re.fullmatch(pattern, value.strip())
    if not match:
        return None
    number = float(match.group(1).replace(",", "."))
    return number if math.isfinite(number) and 0 <= number <= 100 else None


def _percentage_attributes(data: dict[str, Any], subject: str) -> dict[str, Any]:
    """Keep textual assessments separate from numeric percentages."""
    values = [
        item["value"]
        for item in _data_list(data.get("grades"))
        if isinstance(item, dict)
        and _subject_name(item) == subject
        and item.get("value") not in (None, "")
    ]
    percentages = []
    other = []
    for value in values:
        parsed = _parse_percent(value, allow_plain=True)
        (other if parsed is None else percentages).append(
            value if parsed is None else parsed
        )
    return {
        "grading_type": "percent",
        "percentages": percentages,
        "unsupported_grades": other,
        "percent_average_unweighted": round(sum(percentages) / len(percentages), 2)
        if percentages
        else None,
    }


def _configured_percent_year(data: dict[str, Any], options: dict[str, Any]) -> bool:
    year = _school_year_display_name(_current_school_year(data))
    return year is not None and year in options.get(CONF_PERCENT_SCHOOL_YEARS, [])


def _grade_scale_unknown(data: dict[str, Any], options: dict[str, Any]) -> bool:
    return (
        bool(options.get(CONF_PERCENT_SCHOOL_YEARS))
        and _school_year_display_name(_current_school_year(data)) is None
    )


def _grade_fingerprint(data: dict[str, Any]) -> str | None:
    """Hash individual grades independent of list order and read receipts."""
    response = data.get("grades")
    if isinstance(response, dict):
        response = response.get("data") if not response.get("error") else None
    if not isinstance(response, list) or any(
        not isinstance(item, dict) for item in response
    ):
        return None
    records = []
    for item in response:
        collection = item.get("collection")
        if not isinstance(collection, dict):
            collection = {}
        record = {
            key: item.get(key)
            for key in (
                "id",
                "value",
                "grade_tendency",
                "tendency",
                "date",
                "collection_id",
            )
        }
        record["subject"] = _subject_name(item)
        record["collection"] = {
            key: collection.get(key) for key in ("id", "type", "date", "weighting")
        }
        records.append(json.dumps(record, sort_keys=True, ensure_ascii=False))
    return hashlib.sha256(
        json.dumps(sorted(records), ensure_ascii=False).encode()
    ).hexdigest()


def _subject_grade_texts(
    data: dict[str, Any],
    subject: str,
) -> tuple[list[str], list[str]]:
    """Return classwork and other grades as text, keeping +/- tendencies."""
    classwork: list[str] = []
    other: list[str] = []
    for item in _data_list(data.get("grades")):
        if not isinstance(item, dict) or _subject_name(item) != subject:
            continue
        if _parse_grade(item.get("value")) is None:
            continue
        text = _grade_text(item)
        if text is None:
            continue
        (classwork if _is_classwork(item) else other).append(text)
    return classwork, other


def _parse_decimal(value: Any) -> float | None:
    """Parse decimal values using comma or dot."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        for key in ("value", "average", "avg", "calculation"):
            parsed = _parse_decimal(value.get(key))
            if parsed is not None:
                return parsed
        return None
    if not isinstance(value, str):
        return None

    match = re.search(r"\d+(?:[,.]\d+)?", value)
    if not match:
        return None
    return float(match.group(0).replace(",", "."))


def _api_average(data: dict[str, Any], subject: str) -> float | None:
    """Return an API-provided average for a subject, if available."""
    for item in _data_list(data.get("finalgrades")):
        if not isinstance(item, dict) or _subject_name(item) != subject:
            continue
        for key in (
            "value_calc",
            "value_calc_int",
            "average",
            "avg",
            "calculation",
            "calculated",
            "calculation_verbal",
            "final_value",
        ):
            value = _parse_grade(item.get(key))
            if value is not None:
                return value
    return None


def _formula_average(
    data: dict[str, Any],
    subject: str,
) -> tuple[float | None, str | None, dict[str, float]]:
    """Calculate a subject average from an API rule or weighted fallback."""
    if _unsupported_grades(data, subject):
        return None, None, {}
    variables = _grade_formula_variables(data, subject)
    if _finalgrade_rules_pending(data, subject):
        return None, None, variables
    rule = _subject_calculation_rule(data, subject) or _fallback_calculation_rule(
        variables
    )
    if rule is None:
        return None, None, variables
    try:
        value = _evaluate_formula(rule, variables)
    except (ValueError, ZeroDivisionError):
        return None, rule, variables
    return (value if 1 <= value <= 6 else None), rule, variables


def _finalgrade_rules_pending(data: dict[str, Any], subject: str) -> bool:
    """Only permit local calculations after relevant API rule requests complete."""
    finalgrades = data.get("finalgrades")
    items = finalgrades.get("data") if isinstance(finalgrades, dict) else finalgrades
    if not isinstance(items, list):
        return True
    details = data.get("finalgrade_details")
    for item in items:
        if not isinstance(item, dict):
            continue
        if _subject_name(item) not in (subject, None):
            continue
        if item.get("id") is None:
            continue
        response = details.get(str(item["id"])) if isinstance(details, dict) else None
        if (
            not isinstance(response, dict)
            or response.get("error")
            or not isinstance(response.get("data"), dict)
        ):
            return True
    return False


def _subject_calculation_rule(data: dict[str, Any], subject: str) -> str | None:
    """Return the newest visible finalgrade calculation rule."""
    details = data.get("finalgrade_details")
    if not isinstance(details, dict):
        return None

    candidates: list[tuple[int, str]] = []
    for response in details.values():
        item = response.get("data") if isinstance(response, dict) else None
        if not isinstance(item, dict) or _subject_name(item) != subject:
            continue
        rule = item.get("calculation_rule")
        if item.get("calculation_for") != "student" or not isinstance(rule, str):
            continue
        try:
            interval_id = int(item.get("interval_id", 0))
        except (TypeError, ValueError):
            interval_id = 0
        candidates.append((interval_id, rule))
    return max(candidates, default=(0, None))[1]


def _fallback_calculation_rule(variables: dict[str, float]) -> str | None:
    """Return a weighted fallback rule for the available grade categories."""
    if variables.get("so_count", 0) and variables.get("ka_count", 0):
        return "0.5*((So_sum)/(So_count))+0.5*((Ka_sum)/(Ka_count))"

    categories = sorted(
        key.removesuffix("_count")
        for key, value in variables.items()
        if key.endswith("_count") and value > 0
    )
    if not categories:
        return None
    if len(categories) == 1:
        category = categories[0]
        return f"1*(({category}_sum)/({category}_count))"

    sums = "+".join(f"{category}_sum" for category in categories)
    counts = "+".join(f"{category}_count" for category in categories)
    return f"({sums})/({counts})"


def _grade_formula_variables(
    data: dict[str, Any],
    subject: str,
) -> dict[str, float]:
    """Build weighted category sums and counts from grade collections."""
    categories: dict[str, list[float]] = {}
    for item in _data_list(data.get("grades")):
        if not isinstance(item, dict) or _subject_name(item) != subject:
            continue
        value = _parse_grade(item.get("value"))
        collection = item.get("collection")
        if value is None or not isinstance(collection, dict):
            continue
        category = _text_value(collection.get("type"))
        if not category:
            continue
        weight = _parse_decimal(collection.get("weighting")) or 1.0
        if weight <= 0:
            continue
        totals = categories.setdefault(category.casefold(), [0.0, 0.0])
        totals[0] += value * weight
        totals[1] += weight

    variables: dict[str, float] = {}
    for category, (weighted_sum, weighted_count) in categories.items():
        variables[f"{category}_sum"] = weighted_sum
        variables[f"{category}_count"] = weighted_count
    return variables


def _evaluate_formula(rule: str, variables: dict[str, float]) -> float:
    """Evaluate numbers, variables and basic arithmetic only."""
    try:
        expression = ast.parse(rule, mode="eval")
    except SyntaxError as err:
        raise ValueError("Invalid calculation rule") from err

    def evaluate(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            try:
                return variables[node.id.casefold()]
            except KeyError as err:
                raise ValueError(f"Unknown variable: {node.id}") from err
        if isinstance(node, ast.BinOp) and type(node.op) in FORMULA_OPERATORS:
            return FORMULA_OPERATORS[type(node.op)](
                evaluate(node.left),
                evaluate(node.right),
            )
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        raise ValueError("Unsupported calculation rule")

    return evaluate(expression)


def _grade_kind_text(grade: dict[str, Any]) -> str:
    """Return searchable text describing the grade type."""
    values: list[str] = []
    for key in (
        "type",
        "grade_type",
        "gradeType",
        "category",
        "collection",
        "local_id",
        "localId",
        "abbreviation",
        "calculation_for",
        "name",
        "title",
        "comment",
        "description",
    ):
        value = grade.get(key)
        if key == "collection" and isinstance(value, dict):
            for nested_key in (
                "type",
                "grade_type",
                "gradeType",
                "category",
                "local_id",
                "localId",
                "abbreviation",
                "name",
                "shortName",
                "short_name",
                "title",
                "value",
                "comment",
                "description",
            ):
                text = _text_value(value.get(nested_key))
                if text:
                    values.append(text)
            continue

        text = _text_value(value)
        if text:
            values.append(text)
    return " ".join(values).lower()


def _is_classwork(grade: dict[str, Any]) -> bool:
    """Return whether a grade should count as classwork."""
    words = set(re.findall(r"[a-zäöüß]+", _grade_kind_text(grade)))
    return any(marker in words for marker in CLASSWORK_MARKERS)


def _subject_grade_values(
    data: dict[str, Any],
    subject: str,
) -> tuple[list[float], list[float]]:
    """Return classwork and other grade values for one subject."""
    classwork_values: list[float] = []
    other_values: list[float] = []
    for item in _data_list(data.get("grades")):
        if not isinstance(item, dict) or _subject_name(item) != subject:
            continue
        value = _parse_grade(item.get("value"))
        if value is None:
            continue
        if _is_classwork(item):
            classwork_values.append(value)
        else:
            other_values.append(value)
    return classwork_values, other_values


def _grade_subjects(data: dict[str, Any]) -> list[str]:
    """Return subjects with at least one parseable grade."""
    subjects: set[str] = set()
    for item in _data_list(data.get("grades")):
        if not isinstance(item, dict) or item.get("value") in (None, ""):
            continue
        subject = _subject_name(item)
        if subject:
            subjects.add(subject)
    for item in _data_list(data.get("finalgrades")):
        if not isinstance(item, dict):
            continue
        subject = _subject_name(item)
        if subject and _api_average(data, subject) is not None:
            subjects.add(subject)
    for year_data in _grade_year_data(data):
        subjects.update(_grade_subjects_from_single_data(year_data))
    return sorted(subjects)


def _grade_subjects_from_single_data(data: dict[str, Any]) -> set[str]:
    """Return grade subjects from one data block without recursing into history."""
    subjects: set[str] = set()
    for item in _data_list(data.get("grades")):
        if not isinstance(item, dict) or item.get("value") in (None, ""):
            continue
        subject = _subject_name(item)
        if subject:
            subjects.add(subject)
    for item in _data_list(data.get("finalgrades")):
        if not isinstance(item, dict):
            continue
        subject = _subject_name(item)
        if subject and _api_average(data, subject) is not None:
            subjects.add(subject)
    return subjects


def _grade_year_data(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return grade data blocks grouped by school year."""
    grade_years = data.get("grade_years")
    if not isinstance(grade_years, dict):
        return []

    values: list[dict[str, Any]] = []
    for item in grade_years.values():
        if not isinstance(item, dict):
            continue
        year_data = {
            "grades": item.get("grades"),
            "finalgrades": item.get("finalgrades"),
            "finalgrade_details": item.get("finalgrade_details"),
            "year": item.get("year"),
        }
        values.append(year_data)
    return values


def _subject_grade_value(data: dict[str, Any], subject: str) -> float | None:
    """Return the rounded grade value for one subject in one data block."""
    if _unsupported_grades(data, subject) or (
        isinstance(data.get("grades"), dict) and data["grades"].get("error")
    ):
        return None
    api_average = _api_average(data, subject)
    if api_average is not None:
        return round(api_average, 2)

    formula_average, _, _ = _formula_average(data, subject)
    if formula_average is not None:
        return round(formula_average, 2)
    return None


def _grade_year_history(
    data: dict[str, Any], subject: str, percent_years: list[str] | None = None
) -> dict[str, float]:
    """Return subject grade values keyed by school year display name."""
    history: dict[str, float] = {}
    for year_data in _grade_year_data(data):
        year_name = _school_year_display_name(year_data.get("year"))
        if not year_name or year_name in (percent_years or []):
            continue
        value = _subject_grade_value(year_data, subject)
        if value is not None:
            history[year_name] = value

    current_year_name = _school_year_display_name(_current_school_year(data))
    current_value = _subject_grade_value(data, subject)
    if current_year_name and (
        current_year_name in (percent_years or []) or _unsupported_grades(data, subject)
    ):
        history.pop(current_year_name, None)
    elif current_year_name and current_value is not None:
        history[current_year_name] = current_value
    return history


def _slug(value: str) -> str:
    """Return a simple slug for unique ids."""
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower())
    return slug.strip("_") or "unknown"


def _subject_icon(subject: str) -> str:
    """Return a matching Material Design icon for a subject."""
    normalized = _normalize_subject(subject)
    words = set(re.findall(r"[a-z0-9]+", normalized))
    for markers, icon in SUBJECT_ICON_RULES:
        for marker in markers:
            normalized_marker = _normalize_subject(marker)
            if normalized_marker in normalized or normalized_marker in words:
                return icon
    return "mdi:school"


def _normalize_subject(value: str) -> str:
    """Return a simple comparable subject name."""
    return (
        value.casefold()
        .replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )


def _sick_absence_days(data: dict[str, Any]) -> set[str]:
    """Return all absence dates that look like sick days."""
    days: set[str] = set()
    for item in _iter_values(data.get("journal_day_student")):
        if not isinstance(item, dict):
            continue

        lesson_date = _parse_date(_find_value(item, DATE_KEYS))
        if lesson_date is None:
            continue

        absent = item.get("present") == 0 or bool(item.get("absence"))
        if not absent:
            continue

        reason = (_absence_text(item.get("absence")) or "").lower()
        if "krank" in reason or "sick" in reason:
            days.add(lesson_date.isoformat())

    return days


def _student_data(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return the first student data dict."""
    selected = student_data_from_data(data)
    if selected is not None:
        return selected

    students = data.get("students")
    if isinstance(students, dict):
        value = students.get("data")
        if isinstance(value, list):
            return next((item for item in value if isinstance(item, dict)), None)
        if isinstance(value, dict):
            return value
    if isinstance(students, list):
        return next((item for item in students if isinstance(item, dict)), None)
    return None


def _student_class(data: dict[str, Any]) -> str | None:
    """Return the student's main class name."""
    student = _student_data(data)
    if not isinstance(student, dict):
        return None

    groups = student.get("meta_groups")
    if isinstance(groups, list):
        main_groups = [
            group
            for group in groups
            if isinstance(group, dict) and group.get("meta") in (1, True)
        ]
        for group in [*main_groups, *groups]:
            if not isinstance(group, dict):
                continue
            text = _text_value(group.get("local_id")) or _text_value(group.get("name"))
            if text:
                return text

    for key in ("class", "class_name", "className", "group", "group_name"):
        text = _text_value(student.get(key))
        if text:
            return text
    return None


def _current_school_year(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return the current or most recently finished school year."""
    years = data.get("years")
    items = years.get("data") if isinstance(years, dict) else years
    if not isinstance(items, list):
        return None

    today = dt_util.now().date()
    parsed: list[tuple[Any, Any, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _school_year_date(item.get("from"))
        end = _school_year_date(item.get("to"))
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


def _school_year_display_name(year: dict[str, Any] | None) -> str | None:
    """Return a compact school year display name."""
    if not isinstance(year, dict):
        return None

    name = _text_value(year.get("name"))
    if name:
        return re.sub(r"^schuljahr\s+", "", name, flags=re.IGNORECASE).strip()

    start = _school_year_date(year.get("from"))
    end = _school_year_date(year.get("to"))
    if start is not None and end is not None:
        return f"{start.year}/{str(end.year)[-2:]}"
    return None


def _school_year_date(value: Any):
    """Parse a school year date value."""
    if not isinstance(value, str):
        return None
    try:
        return dt_util.parse_date(value)
    except (TypeError, ValueError):
        return None


def _weekday_key(index: int) -> str:
    """Return stundenplan-card weekday keys."""
    return ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")[index]


def _event_cell_text(event: Any) -> str:
    """Return a compact stundenplan-card cell text for one lesson event."""
    parts = [event.summary]
    if event.description:
        parts.extend(
            line.strip() for line in event.description.splitlines() if line.strip()
        )
    return "\n".join(part for part in parts if part)


def _event_cell_style(event: Any) -> dict[str, Any] | None:
    """Return stundenplan-card cell styling for special lesson states."""
    description = event.description or ""
    if event.summary.startswith("Ausfall:"):
        return {
            "bg": "#d32f2f",
            "bg_alpha": 0.82,
            "color": "#ffffff",
        }
    if "Vertretung für:" in description:
        return {
            "bg": "#3159e7",
            "bg_alpha": 0.82,
            "color": "#ffffff",
        }
    return None


def _timetable_card_display_offset(
    week_offset: int,
    weekday: int,
    *,
    auto_advance_weekend: bool = True,
) -> int:
    """Return the displayed week offset for the timetable card."""
    if auto_advance_weekend and week_offset == 0 and weekday >= 5:
        return 1
    return week_offset


def _timetable_card_selected_offset(
    coordinator: BesteSchuleDataUpdateCoordinator,
) -> int:
    """Return the week selected through the timetable card navigation."""
    selected = coordinator.timetable_card_week_offset
    if selected is not None:
        return selected
    return _timetable_card_display_offset(0, dt_util.now().weekday())


def _timetable_card_rows(
    coordinator: BesteSchuleDataUpdateCoordinator,
    week_offset: int,
    *,
    auto_advance_weekend: bool = True,
) -> list[dict[str, Any]]:
    """Return week rows compatible with fabel-smith/stundenplan-card."""
    now = dt_util.now()
    display_offset = _timetable_card_display_offset(
        week_offset,
        now.weekday(),
        auto_advance_weekend=auto_advance_weekend,
    )
    cache_key = (coordinator.data_revision, now.date(), display_offset)
    cached = coordinator.timetable_card_cache.get(cache_key)
    if cached is not None:
        return cached
    week_start = (
        now - timedelta(days=now.weekday()) + timedelta(weeks=display_offset)
    ).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    week_end = week_start + timedelta(days=7)
    events = [
        event
        for event in _coordinator_lesson_events(
            coordinator,
            include_cancelled=True,
        )
        if event.end > week_start and event.start < week_end
    ]
    rows: dict[int, dict[str, Any]] = {}
    fallback_numbers: dict[tuple[str, str], int] = {}
    fallback_number = 100
    normal_period_map = _period_time_map(coordinator.data)
    daily_period_maps: dict[Any, dict[int, tuple[Any, Any]]] = {}

    for event in events:
        weekday = event.start.weekday()
        if weekday > 4:
            continue

        start = event.start.strftime("%H:%M")
        end = event.end.strftime("%H:%M")
        lesson_date = event.start.date()
        period_map = daily_period_maps.get(lesson_date)
        if period_map is None:
            period_map = _period_time_map(coordinator.data, lesson_date)
            daily_period_maps[lesson_date] = period_map
        number = next(
            (
                period_number
                for period_number, period_times in period_map.items()
                if period_times
                == (
                    event.start.timetz().replace(tzinfo=None),
                    event.end.timetz().replace(tzinfo=None),
                )
            ),
            None,
        )
        if number is None:
            fallback_key = (start, end)
            number = fallback_numbers.get(fallback_key)
            if number is None:
                number = fallback_number
                fallback_numbers[fallback_key] = number
                fallback_number += 1
        normal_times = normal_period_map.get(number)
        row_start = normal_times[0].strftime("%H:%M") if normal_times else start
        row_end = normal_times[1].strftime("%H:%M") if normal_times else end
        row = rows.setdefault(
            number,
            {
                "ID": number,
                "Stunde": f"{row_start}-{row_end}",
                "time": f"{row_start}-{row_end}",
                "start": row_start,
                "end": row_end,
                "Mo": "",
                "Di": "",
                "Mi": "",
                "Do": "",
                "Fr": "",
                "cell_styles": [None, None, None, None, None],
                "cell_times": [None, None, None, None, None],
            },
        )
        day_key = _weekday_key(weekday)
        cell = _event_cell_text(event)
        row[day_key] = f"{row[day_key]}\n\n{cell}".strip() if row[day_key] else cell
        row["cell_times"][weekday] = {
            "start": start,
            "end": end,
            "time": f"{start}-{end}",
        }
        style = _event_cell_style(event)
        if style:
            row["cell_styles"][weekday] = style

    result = [
        {
            key: value
            for key, value in rows[key].items()
            if key not in {"cell_styles", "cell_times"} or any(value)
        }
        for key in sorted(rows)
    ]
    coordinator.timetable_card_cache[cache_key] = result
    return result


def _timetable_card_days() -> list[str]:
    """Return stundenplan-card day columns."""
    return ["Mo", "Di", "Mi", "Do", "Fr"]


def _timetable_card_meta_days(
    week_offset: int,
    *,
    auto_advance_weekend: bool = True,
) -> list[str]:
    """Return week dates for stundenplan-card headers."""
    now = dt_util.now()
    display_offset = _timetable_card_display_offset(
        week_offset,
        now.weekday(),
        auto_advance_weekend=auto_advance_weekend,
    )
    week_start = (
        now.date() - timedelta(days=now.weekday()) + timedelta(weeks=display_offset)
    )
    return [
        (week_start + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(5)
    ]


class BesteSchuleClassSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Expose the student's main class."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:google-classroom"
    _attr_translation_key = "school_class"

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: BesteSchuleDataUpdateCoordinator,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = (
            f"{coordinator.unique_id_prefix(entry.entry_id)}_school_class"
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> str | None:
        """Return the student's main class."""
        return _student_class(self.coordinator.data)


class BesteSchuleSchoolYearSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Expose the current school year."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-range"
    _attr_translation_key = "school_year"

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: BesteSchuleDataUpdateCoordinator,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = (
            f"{coordinator.unique_id_prefix(entry.entry_id)}_school_year"
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> str | None:
        """Return the current school year."""
        return _school_year_display_name(_current_school_year(self.coordinator.data))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the school year details used by the integration."""
        year = _current_school_year(self.coordinator.data)
        if not isinstance(year, dict):
            return {}
        return {
            "id": year.get("id"),
            "ids": year.get("ids"),
            "name": year.get("name"),
            "from": year.get("from"),
            "to": year.get("to"),
        }


class BesteSchuleTimetableCardSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Expose timetable rows for fabel-smith/stundenplan-card."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:table-clock"

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: BesteSchuleDataUpdateCoordinator,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = (
            f"{coordinator.unique_id_prefix(entry.entry_id)}_timetable_card"
        )
        self._attr_translation_key = "timetable_card"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> int:
        """Return the number of timetable rows."""
        return len(_timetable_card_rows(self.coordinator, 0))

    def _week_offset_entity_id(self) -> str | None:
        """Return the registered number entity used by stundenplan-card."""
        if self.hass is None:
            return None
        entity_registry = er.async_get(self.hass)
        return entity_registry.async_get_entity_id(
            "number",
            DOMAIN,
            f"{self.coordinator.unique_id_prefix(self._entry.entry_id)}"
            "_timetable_week_offset",
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return rows in formats consumed by stundenplan-card."""
        legacy_rows = _timetable_card_rows(self.coordinator, 0)
        week_offset = _timetable_card_selected_offset(self.coordinator)
        rows_table = _timetable_card_rows(
            self.coordinator,
            week_offset,
            auto_advance_weekend=False,
        )
        attributes: dict[str, Any] = {
            "plan": legacy_rows,
            "rows_table": rows_table,
            "meta": {
                "days": _timetable_card_meta_days(
                    week_offset,
                    auto_advance_weekend=False,
                )
            },
        }
        if week_offset_entity := self._week_offset_entity_id():
            attributes["week_offset_entity"] = week_offset_entity
        return attributes


class BesteSchuleSickDaysSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Count known sick absence days."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-remove"
    _attr_state_class = SensorStateClass.TOTAL
    _attr_translation_key = "sick_days"

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: BesteSchuleDataUpdateCoordinator,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = (
            f"{coordinator.unique_id_prefix(entry.entry_id)}_sick_days"
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> int:
        """Return the number of known sick days."""
        return len(_sick_absence_days(self.coordinator.data))

    @property
    def extra_state_attributes(self) -> dict[str, list[str]]:
        """Return the dates counted by this sensor."""
        return {"dates": sorted(_sick_absence_days(self.coordinator.data))}


class BesteSchuleLessonSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Expose the current or next timetable lesson."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: BesteSchuleDataUpdateCoordinator,
        kind: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._kind = kind
        self._attr_translation_key = kind
        self._attr_unique_id = f"{coordinator.unique_id_prefix(entry.entry_id)}_{kind}"

    async def async_added_to_hass(self) -> None:
        """Register for exact lesson-boundary updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            lesson_boundary_manager(self.coordinator).async_register(
                self._handle_boundary_update
            )
        )

    @callback
    def _handle_boundary_update(self) -> None:
        """Write state exactly when a lesson starts or ends."""
        self.async_write_ha_state()

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> str | None:
        """Return the lesson summary."""
        event = self._event
        return event.summary if event else None

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Return useful lesson details."""
        event = self._event
        return {
            "start": event.start.isoformat() if event else None,
            "end": event.end.isoformat() if event else None,
            "location": event.location if event else None,
            "description": event.description if event else None,
        }

    @property
    def _event(self) -> Any | None:
        """Return the selected lesson event."""
        now = dt_util.now()
        events = _cached_lesson_events(
            self.coordinator,
            now - timedelta(minutes=1),
            now + timedelta(days=TIMETABLE_CACHE_DAYS),
        )
        if self._kind == "current_lesson":
            return next(
                (event for event in events if event.start <= now < event.end), None
            )
        return next((event for event in events if event.start > now), None)


class BesteSchuleGradeFingerprintSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Expose a stable change detector for all individual grades of one child."""

    _attr_has_entity_name = True
    _attr_name = "Noten Fingerabdruck"
    _attr_icon = "mdi:playlist-check"

    def __init__(
        self, entry: ConfigEntry, coordinator: BesteSchuleDataUpdateCoordinator
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = (
            f"{coordinator.unique_id_prefix(entry.entry_id)}_grade_fingerprint"
        )

    @property
    def device_info(self) -> DeviceInfo:
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> str | None:
        return _grade_fingerprint(self.coordinator.data)


class BesteSchuleGradeAverageSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Average grade sensor for one subject."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: BesteSchuleDataUpdateCoordinator,
        subject: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._subject = subject
        self._attr_name = f"Note {subject}"
        self._attr_icon = _subject_icon(subject)
        self._attr_unique_id = f"{coordinator.unique_id_prefix(entry.entry_id)}_grade_average_{_slug(subject)}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> float | None:
        """Return the rounded subject grade."""
        if _configured_percent_year(
            self.coordinator.data, self._entry.options
        ) or _grade_scale_unknown(self.coordinator.data, self._entry.options):
            return None
        return _subject_grade_value(self.coordinator.data, self._subject)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return details for the grade average."""
        data, options = self.coordinator.data, self._entry.options
        if _configured_percent_year(data, options) or _grade_scale_unknown(
            data, options
        ):
            attrs = {
                "subject": self._subject,
                "source": "percentage_sensor",
                "classwork_grades": [],
                "other_grades": [],
                "count": 0,
                "classwork_count": 0,
                "other_count": 0,
            }
            if _configured_percent_year(data, options):
                attrs.update(_percentage_attributes(data, self._subject))
            else:
                attrs["grading_type"] = "unknown"
            attrs.update(
                _grade_year_history(
                    data, self._subject, options.get(CONF_PERCENT_SCHOOL_YEARS, [])
                )
            )
            return attrs
        unsupported = _unsupported_grades(self.coordinator.data, self._subject)
        api_average = (
            None if unsupported else _api_average(self.coordinator.data, self._subject)
        )
        api_rule = _subject_calculation_rule(self.coordinator.data, self._subject)
        formula_average, calculation_rule, formula_variables = _formula_average(
            self.coordinator.data,
            self._subject,
        )
        classwork_values, other_values = self._grouped_values

        attributes = {
            "subject": self._subject,
            "source": (
                "api_value"
                if api_average is not None
                else "api_formula"
                if api_rule is not None and formula_average is not None
                else "weighted_fallback"
                if formula_average is not None
                else "unavailable"
            ),
            "calculation_rule": calculation_rule,
            "calculation_rule_source": (
                "pending"
                if _finalgrade_rules_pending(data, self._subject)
                else "api"
                if api_rule is not None
                else "fallback"
                if calculation_rule is not None
                else None
            ),
            "formula_result": (
                round(formula_average, 2) if formula_average is not None else None
            ),
            "formula_variables": {
                key: round(value, 4) for key, value in formula_variables.items()
            },
            "count": len(classwork_values) + len(other_values),
            "classwork_count": len(classwork_values),
            "other_count": len(other_values),
            "classwork_grades": classwork_values,
            "other_grades": other_values,
        }
        if unsupported:
            percentages = [_parse_percent(value) for value in unsupported]
            attributes["grading_type"] = (
                "percent"
                if all(value is not None for value in percentages)
                and not classwork_values
                and not other_values
                else "unsupported"
            )
            attributes["unsupported_grades"] = unsupported
            if attributes["grading_type"] == "percent":
                attributes["percentages"] = percentages
                attributes["percent_average_unweighted"] = round(
                    sum(percentages) / len(percentages), 2
                )
        if {**DEFAULT_OPTIONS, **self._entry.options}.get(CONF_SHOW_GRADE_TENDENCY):
            # Tendencies are display-only: beste.schule counts a 2+ or 2- as a 2 in averages.
            classwork_texts, other_texts = _subject_grade_texts(
                self.coordinator.data, self._subject
            )
            attributes["classwork_grades_text"] = classwork_texts
            attributes["other_grades_text"] = other_texts
        history = _grade_year_history(
            self.coordinator.data,
            self._subject,
            self._entry.options.get(CONF_PERCENT_SCHOOL_YEARS, []),
        )
        if history:
            attributes.update(history)
        return attributes

    @property
    def _grouped_values(self) -> tuple[list[float], list[float]]:
        """Return all parseable grades grouped by type."""
        return _subject_grade_values(self.coordinator.data, self._subject)


class BesteSchulePercentageSensor(
    CoordinatorEntity[BesteSchuleDataUpdateCoordinator], SensorEntity
):
    """Expose percentages separately to preserve existing school-grade statistics."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: BesteSchuleDataUpdateCoordinator,
        subject: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._subject = subject
        self._attr_name = f"Bewertung {subject} Prozent"
        self._attr_icon = _subject_icon(subject)
        self._attr_unique_id = f"{coordinator.unique_id_prefix(entry.entry_id)}_percentage_average_{_slug(subject)}"

    @property
    def device_info(self) -> DeviceInfo:
        return besteschule_device_info(self._entry, self.coordinator.data)

    @property
    def native_value(self) -> float | None:
        if not _configured_percent_year(self.coordinator.data, self._entry.options):
            return None
        return _percentage_attributes(self.coordinator.data, self._subject)[
            "percent_average_unweighted"
        ]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        options = self._entry.options
        attrs = {"subject": self._subject, "source": "unweighted_percentage"}
        for year_data in _grade_year_data(data):
            name = _school_year_display_name(year_data.get("year"))
            if name in options.get(CONF_PERCENT_SCHOOL_YEARS, []):
                value = _percentage_attributes(year_data, self._subject)[
                    "percent_average_unweighted"
                ]
                if value is not None:
                    attrs[name] = value
        if _configured_percent_year(data, options):
            attrs.update(_percentage_attributes(data, self._subject))
            name = _school_year_display_name(_current_school_year(data))
            attrs.pop(name, None)
            if self.native_value is not None:
                attrs[name] = self.native_value
        return attrs
