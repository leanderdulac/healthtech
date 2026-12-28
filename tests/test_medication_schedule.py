"""Sugestão determinística de horários a partir da posologia do cadastro ACS."""

from src.acs.medication_schedule import (
    public_medication,
    reminder_times_for,
    suggest_times_from_dosage,
    times_in_window,
)


def test_common_portuguese_posology():
    assert suggest_times_from_dosage("12/12h") == ["08:00", "20:00"]
    assert suggest_times_from_dosage("de 12 em 12 horas") == ["08:00", "20:00"]
    # 22:00 fica fora da janela padrão 08:00–20:00.
    assert suggest_times_from_dosage("8/8h") == ["08:00", "16:00"]
    assert suggest_times_from_dosage("às 8h") == ["08:00"]
    assert suggest_times_from_dosage("1x ao dia") == ["08:00"]
    assert suggest_times_from_dosage("manhã") == ["08:00"]
    assert suggest_times_from_dosage("noite") == ["20:00"]
    assert suggest_times_from_dosage("tomar com água") == []
    assert suggest_times_from_dosage("") == []
    assert suggest_times_from_dosage(None) == []


def test_brazilian_nursing_posology_forms():
    assert suggest_times_from_dosage("1cp ao dia") == ["08:00"]
    assert suggest_times_from_dosage("1pc ao dia") == ["08:00"]
    assert suggest_times_from_dosage("1 comp ao dia") == ["08:00"]
    assert suggest_times_from_dosage("1 comprimido ao dia") == ["08:00"]
    assert suggest_times_from_dosage("2cp ao dia") == ["08:00", "20:00"]
    assert suggest_times_from_dosage("1cp de 12h em 12h") == ["08:00", "20:00"]
    assert suggest_times_from_dosage("12/12h") == ["08:00", "20:00"]
    assert suggest_times_from_dosage("de 12 em 12 horas") == ["08:00", "20:00"]
    assert suggest_times_from_dosage("8/8h") == ["08:00", "16:00"]
    assert suggest_times_from_dosage("de 8 em 8h") == ["08:00", "16:00"]
    assert suggest_times_from_dosage("6/6h") == ["08:00", "14:00", "20:00"]
    assert suggest_times_from_dosage("1cp manhã e noite") == ["08:00", "20:00"]
    assert suggest_times_from_dosage("1cp à noite") == ["20:00"]
    assert suggest_times_from_dosage("1cp em jejum") == ["08:00"]
    assert suggest_times_from_dosage("1 vez ao dia") == ["08:00"]
    assert suggest_times_from_dosage("uma vez ao dia") == ["08:00"]
    assert suggest_times_from_dosage("diário") == ["08:00"]


def test_explicit_times_win_over_inference():
    item = {"name": "Losartana", "dosage": "12/12h", "times": ["09:00"]}
    assert reminder_times_for(item) == ["09:00"]
    inferred = {"name": "Losartana", "dosage": "12/12h"}
    assert reminder_times_for(inferred) == ["08:00", "20:00"]


def test_public_medication_keeps_legacy_shape():
    assert public_medication({"name": "Losartana 50 mg", "dosage": "1 pela manhã"}) == {
        "name": "Losartana 50 mg",
        "dosage": "1 pela manhã",
    }
    structured = public_medication(
        {"name": "Losartana", "dosage": "1 cp", "times": ["08:00"], "days_of_week": [1, 2, 3, 4, 5], "as_needed": False}
    )
    assert structured["times"] == ["08:00"]
    assert structured["days_of_week"] == [1, 2, 3, 4, 5]
    assert structured["as_needed"] is False


def test_window_filters_outside_hours():
    assert times_in_window(["07:59", "08:00", "20:00", "20:01"]) == ["08:00", "20:00"]


def test_night_period_survives_clock_outside_window():
    assert suggest_times_from_dosage("tomar à noite às 21h") == ["20:00"]
    assert suggest_times_from_dosage("1cp à noite às 21h") == ["20:00"]
    assert suggest_times_from_dosage("às 21h") == []
    assert suggest_times_from_dosage("tomar à noite às 20h") == ["20:00"]
