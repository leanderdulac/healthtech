"""Lembretes WhatsApp a partir do cadastro ACS: opt-in, rascunho e ativação pela enfermagem."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

os.environ["APP_MODE"] = "secure"
os.environ["AUTH_DISABLED"] = "false"
os.environ["ENVIRONMENT"] = "development"
os.environ.setdefault("SECRET_SALT", "test-salt-not-for-production-use-32b")

from app.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import whatsapp_care as care  # noqa: E402
from src.acs import store  # noqa: E402
from src.ops import operational_patients as op  # noqa: E402
from tests.test_acs_api import _h  # noqa: E402
from tests.test_acs_caregiver_medications import _apply_018  # noqa: E402
from tests.test_acs_registry_consent import TERR  # noqa: E402
from tests.test_acs_risk_eligibility import MIG019, _statements, facts  # noqa: E402

pytest_plugins = ("tests.test_acs_api",)

WRITE = {"X-API-Key": "ht_care_write_test_key_32chars_token"}
MIG020 = (
    Path(__file__).resolve().parents[1]
    / "saude_responsiva_secure"
    / "migrations"
    / "020_acs_whatsapp_reminders_opt_in.sql"
)


def _apply_020(engine) -> None:
    sql = "\n".join(ln.split("--", 1)[0] for ln in MIG020.read_text(encoding="utf-8").splitlines())
    with engine.begin() as conn:
        for stmt in (s.strip() for s in sql.split(";")):
            if stmt:
                conn.execute(text(stmt.replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN")))
    store._ENROLLMENT_HAS_OPT_IN.clear()
    op._ENROLLMENT_HAS_OPT_IN.clear()


@pytest.fixture
def wa_acs_env(acs_env, monkeypatch):
    client, engine = acs_env
    _apply_018(engine)
    _apply_020(engine)
    care.apply_schema(engine)
    monkeypatch.setenv("ACS_API_ENABLED", "true")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as full:
        yield full, engine, client
    store._ENROLLMENT_HAS_OPT_IN.clear()
    op._ENROLLMENT_HAS_OPT_IN.clear()
    get_settings.cache_clear()


def test_migration_020_is_additive():
    sql = MIG020.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS" in sql
    assert "DROP" not in "\n".join(ln for ln in sql.splitlines() if not ln.strip().startswith("--")).upper()


def test_legacy_medication_payload_still_accepted(wa_acs_env):
    _full, _engine, acs = wa_acs_env
    r = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio WA",
            "medications": [{"name": "Losartana 50 mg", "dosage": "1 comprimido pela manhã"}],
            **TERR,
        },
        headers=_h(idem="WA-LEGACY-0001"),
    )
    assert r.status_code == 201, r.text
    assert r.json()["medications"] == [{"name": "Losartana 50 mg", "dosage": "1 comprimido pela manhã"}]
    assert r.json().get("whatsapp_reminders_opt_in") is None


def test_opt_in_creates_consent_and_draft_without_active_reminders(wa_acs_env):
    full, _engine, acs = wa_acs_env
    r = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio WA",
            "phone": "31988881032",
            "medications": [{"name": "Losartana 50 mg", "dosage": "12/12h"}],
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "PATIENT"},
            **TERR,
        },
        headers=_h(idem="WA-OPTIN-0001"),
    )
    assert r.status_code == 201, r.text
    pid = r.json()["patient_id"]
    assert r.json()["whatsapp_reminders_opt_in"]["granted"] is True

    overview = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE)
    assert overview.status_code == 200, overview.text
    body = overview.json()
    assert body["phones"]["patient_ready"] is True
    assert body["phones"]["patient_masked"]
    assert "31988881032" not in overview.text
    assert body["enrollment_medications"][0]["times"] == ["08:00", "20:00"]
    assert body["acs_plan"]["status"] == "DRAFT"
    assert body["acs_plan"]["origin"] == "ACS_ENROLLMENT"
    assert body["governance"]["acs_cannot_reconcile"] is True
    preview = body.get("preview") or {}
    assert preview.get("schedules") == []


def test_nurse_one_click_activates_reconciled_reminders(wa_acs_env):
    full, _engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio WA",
            "phone": "+5531988881032",
            "medications": [
                {"name": "Losartana 50 mg", "dosage": "1x ao dia", "times": ["08:00"], "days_of_week": [1, 2, 3, 4, 5, 6, 7]}
            ],
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "PATIENT", "evidence": "ACS_ENROLLMENT_OPT_IN"},
            **TERR,
        },
        headers=_h(idem="WA-ACT-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]

    missing = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT"},
    )
    assert missing.status_code == 422, missing.text
    assert "reconciled_by" in missing.text

    activated = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT", "reconciled_by": "PROF-SINT-ENF01"},
    )
    assert activated.status_code == 200, activated.text
    result = activated.json()["result"]
    assert result["plan"]["status"] == "ACTIVE"
    assert result["schedules"]
    assert result["schedules"][0]["local_times"] == ["08:00"]

    replay = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "SYNC_FROM_ENROLLMENT"},
    )
    assert replay.status_code == 200, replay.text


def test_opt_in_without_phone_does_not_grant_consent(wa_acs_env):
    _full, _engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Sem Fone",
            "medications": [{"name": "Losartana", "dosage": "manhã"}],
            "whatsapp_reminders_opt_in": {"granted": True},
            **TERR,
        },
        headers=_h(idem="WA-NOPHONE-0001"),
    )
    assert created.status_code == 422, created.text
    assert "consentimento" in created.text.lower() or "telefone" in created.text.lower()


def test_activate_unrecognized_posology_returns_422_without_activating(wa_acs_env):
    full, engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Posologia",
            "phone": "31988881032",
            "medications": [
                {"name": "Losartana", "dosage": "tomar com agua"},
                {"name": "Metformina", "dosage": "conforme receita"},
            ],
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "PATIENT"},
            **TERR,
        },
        headers=_h(idem="WA-ZERO-SCH-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    overview = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE).json()
    assert overview["can_activate"] is False
    activated = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT", "reconciled_by": "PROF-SINT-ENF01"},
    )
    assert activated.status_code == 422, activated.text
    assert "Losartana" in activated.text and "Metformina" in activated.text
    plan = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE).json()["acs_plan"]
    assert plan is None or plan["status"] != "ACTIVE"
    with engine.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM wa_care_schedules")).scalar()
    assert int(n or 0) == 0


def test_activate_without_consent_returns_422(wa_acs_env):
    full, _engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Sem Aceite",
            "phone": "31988881032",
            "medications": [{"name": "Losartana", "dosage": "1cp ao dia"}],
            **TERR,
        },
        headers=_h(idem="WA-NOCONS-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    activated = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT", "reconciled_by": "PROF-SINT-ENF01"},
    )
    assert activated.status_code == 422, activated.text
    assert "consentimento" in activated.text.lower()


def test_brazilian_posology_activates_four_daily_reminders(wa_acs_env):
    full, _engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Quatro Cp",
            "phone": "031988881032",
            "medications": [
                {"name": "Losartana", "dosage": "1cp ao dia"},
                {"name": "AAS", "dosage": "1pc ao dia"},
                {"name": "Sinvastatina", "dosage": "1cp à noite"},
                {"name": "Omeprazol", "dosage": "1cp em jejum"},
            ],
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "PATIENT"},
            **TERR,
        },
        headers=_h(idem="WA-FOUR-CP-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    overview = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE).json()
    assert overview["phones"]["patient_ready"] is True
    times = [m["times"] for m in overview["enrollment_medications"]]
    assert times[0] == ["08:00"]
    assert times[1] == ["08:00"]
    activated = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT", "reconciled_by": "PROF-SINT-ENF01"},
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["result"]["plan"]["status"] == "ACTIVE"
    assert len(activated.json()["result"]["schedules"]) == 4


def test_interval_12h_em_12h_not_parsed_as_noon(wa_acs_env):
    full, _engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Intervalo",
            "phone": "31988881032",
            "medications": [{"name": "Amoxicilina", "dosage": "1cp de 12h em 12h"}],
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "PATIENT"},
            **TERR,
        },
        headers=_h(idem="WA-12H-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    overview = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE).json()
    assert overview["enrollment_medications"][0]["times"] == ["08:00", "20:00"]


def test_both_opt_in_with_leading_zero_records_patient_and_caregiver(wa_acs_env):
    full, _engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Dois Fones",
            "phone": "031988881032",
            "caregiver_phone": "31977771032",
            "caregiver_name": "Cuidador Ficticio",
            "medications": [{"name": "Losartana", "dosage": "1x ao dia"}],
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "BOTH"},
            **TERR,
        },
        headers=_h(idem="WA-BOTH-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    overview = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE).json()
    roles = sorted(c["recipient_role"] for c in overview["consents"])
    assert roles == ["CAREGIVER", "PATIENT"]


def test_invalid_phone_is_rejected_with_clear_message(wa_acs_env):
    _full, _engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Fone Ruim",
            "phone": "219888810321",
            **TERR,
        },
        headers=_h(idem="WA-BADPHONE-0001"),
    )
    assert created.status_code == 422, created.text
    assert "Telefone inválido" in created.text or "telefone" in created.text.lower()


def test_nurse_can_patch_acs_patient_and_set_manual_times(wa_acs_env):
    full, engine, acs = wa_acs_env
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Enfermagem",
            "phone": "31988881032",
            "medications": [{"name": "Losartana", "dosage": "tomar com agua"}],
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "PATIENT"},
            **TERR,
        },
        headers=_h(idem="WA-NURSE-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    version = created.json()["registry_version"]
    with engine.begin() as conn:
        for stmt in _statements(MIG019):
            conn.execute(text(stmt.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")))
    store._RISK_TABLE_EXISTS.clear()

    denied = full.patch(
        f"/api/v1/acs/patients/{pid}",
        json={"display_name": "Paciente Ficticio Enfermagem"},
        headers={"X-API-Key": "ht_read_test_key_32chars_long_token", "Idempotency-Key": "WA-NURSE-DENY-01", "If-Match": f'"{version}"'},
    )
    assert denied.status_code == 403, denied.text

    patched = full.patch(
        f"/api/v1/acs/patients/{pid}",
        json={
            "display_name": "Paciente Ficticio Enfermagem Editado",
            "phone": "31988881099",
            "medications": [{"name": "Losartana", "dosage": "tomar com agua", "times": ["09:00"]}],
            "risk_input": facts(active_disease_count=1, continuous_medication_count=1),
        },
        headers={**WRITE, "Idempotency-Key": "WA-NURSE-PATCH-01", "If-Match": f'"{version}"'},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["display_name"] == "Paciente Ficticio Enfermagem Editado"
    assert patched.json()["medications"][0]["times"] == ["09:00"]
    assert patched.json()["risk_assessment"]["risk_rule_version"] == "next2u-hospitalization-risk-v1"
    assert patched.json()["risk_assessment"]["facts_source"] == "CLINIC_NURSING"

    detail = full.get(f"/api/v1/acs/patients/{pid}", headers=WRITE)
    assert detail.status_code == 200, detail.text
    assert detail.json()["registry_version"] == patched.json()["registry_version"]

    manual = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={
            "command": "SET_MEDICATION_REMINDER_TIMES",
            "medications": [{"name": "Losartana", "dosage": "tomar com agua", "times": ["10:00"]}],
        },
    )
    assert manual.status_code == 200, manual.text
    assert manual.json()["overview"]["enrollment_medications"][0]["times"] == ["10:00"]

    activated = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT", "reconciled_by": "PROF-SINT-ENF01"},
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["result"]["schedules"][0]["local_times"] == ["10:00"]


def test_polymedicated_eight_meds_activate_with_two_daily_slots(wa_acs_env):
    full, engine, acs = wa_acs_env
    medications = (
        [{"name": f"Remedio A{i}", "dosage": "1cp ao dia", "times": ["08:00"]} for i in range(1, 6)]
        + [{"name": f"Remedio B{i}", "dosage": "1cp à noite", "times": ["20:00"]} for i in range(1, 4)]
    )
    created = acs.post(
        "/api/v1/acs/patients",
        json={
            "display_name": "Paciente Ficticio Polimedicado",
            "phone": "31988881032",
            "medications": medications,
            "whatsapp_reminders_opt_in": {"granted": True, "recipient_role": "PATIENT"},
            **TERR,
        },
        headers=_h(idem="WA-POLY-0001"),
    )
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    overview = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE).json()
    assert overview["can_activate"] is True
    assert "daily_reminder_limit" not in overview["blocked_reasons"]
    assert len(overview["enrollment_medications"]) == 8
    activated = full.post(
        f"/api/v1/patients/{pid}/whatsapp/commands",
        headers=WRITE,
        json={"command": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT", "reconciled_by": "PROF-SINT-ENF01"},
    )
    assert activated.status_code == 200, activated.text
    result = activated.json()["result"]
    assert result["plan"]["status"] == "ACTIVE"
    assert len(result["schedules"]) == 8
    assert result.get("blocked_reasons") == []
    with engine.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM wa_care_schedules WHERE status='ACTIVE'")).scalar()
    assert int(n) == 8
    overview = activated.json()["overview"]
    assert overview["acs_plan"]["status"] == "ACTIVE"
    assert overview["can_activate"] is True
