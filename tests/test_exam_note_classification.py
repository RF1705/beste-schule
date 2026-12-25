"""Regression tests for journal note classification."""

import pytest

from custom_components.beste_schule.calendar import _is_exam_note, _is_homework_note


@pytest.mark.parametrize("note_type", ["WÜ", "TÜ", "WUE", "TUE", "KA", "LK"])
def test_exam_abbreviations_are_recognized(note_type: str) -> None:
    assert _is_exam_note({"type": note_type, "description": "Mathematik"})


@pytest.mark.parametrize(
    "description",
    [
        "Wissensüberprüfung",
        "Wissensueberpruefung",
        "tägliche Übung",
        "taegliche Uebung",
    ],
)
def test_exam_full_names_are_recognized(description: str) -> None:
    assert _is_exam_note({"type": "Sonstiges", "description": description})


def test_homework_with_exam_mention_is_not_exam() -> None:
    note = {"type": "HA", "description": "Lernen für die Klassenarbeit"}
    assert _is_homework_note(note)
    assert not _is_exam_note(note)


def test_exam_abbreviation_is_not_matched_inside_other_words() -> None:
    assert not _is_exam_note({"type": "Sonstiges", "description": "Tür öffnen"})


@pytest.mark.parametrize("kind", [{"name": "Stundenthema"}, "Exkursion", "HA"])
def test_specific_non_exam_type_ignores_description(kind) -> None:
    assert not _is_exam_note({"type": kind, "description": "Test und Arbeit"})


@pytest.mark.parametrize("kind", [None, "", "Sonstiges", {"name": "Notiz"}])
def test_generic_type_uses_whole_words(kind) -> None:
    assert _is_exam_note({"type": kind, "description": "Mathe (LK): Test!"})
    assert not _is_exam_note({"type": kind, "description": "Gruppenarbeit, Testphase"})


def test_exam_type_wins_over_homework_mention() -> None:
    assert _is_exam_note(
        {"type": {"name": "Klassenarbeit"}, "description": "Keine Hausaufgaben"}
    )
