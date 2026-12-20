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
    assert missing.status_code == 200, missing.text
    assert "reconciled_by_required" in missing.json()["result"]["blocked_reasons"]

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
    full, _engine, acs = wa_acs_env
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
    assert created.status_code == 201, created.text
    pid = created.json()["patient_id"]
    overview = full.get(f"/api/v1/patients/{pid}/whatsapp", headers=WRITE).json()
    assert overview["consents"] == []
    assert "no_valid_phone" in overview["blocked_reasons"] or overview["can_activate"] is False
