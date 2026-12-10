"""WhatsApp/SM Click — lembretes de medicação e avisos de plano de cuidado.

Só dados sintéticos (PAT-SINT-*, telefones fictícios +55119000000xx).
Nenhuma chamada de rede real: o push usa httpx.MockTransport.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

os.environ["APP_MODE"] = "secure"
os.environ["AUTH_DISABLED"] = "false"
os.environ["ENVIRONMENT"] = "development"
os.environ.setdefault("SECRET_SALT", "test-salt-not-for-production-use-32b")

from app.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import durable_readings  # noqa: E402
from app.services import whatsapp_care as care  # noqa: E402
from app.services import whatsapp_care_smclick as push  # noqa: E402
from src.ops import operational_patients  # noqa: E402

ADMIN = {"X-API-Key": "ht_admin_test_key_32chars_long_token"}
READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
SMCLICK = {"X-API-Key": "ht_smclick_care_test_key_32chars_token"}
WEB = {"X-API-Key": "ht_care_write_test_key_32chars_token"}
SMCLICK_READ_KEY = "smclick_read_synthetic_key_0123456789abcdef"

# Quarta 09/12/2026 12:00 BRT = 15:00 UTC.
FIXED_NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
YESTERDAY = (FIXED_NOW - timedelta(days=1)).isoformat()

P1 = "PAT-SINT-0001"
P2 = "PAT-SINT-0002"
NURSE = "PROF-SINT-ENF01"


@pytest.fixture
def clock(monkeypatch):
    state = {"now": FIXED_NOW}
    monkeypatch.setattr(care, "utcnow", lambda: state["now"])
    return state


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("WHATSAPP_CARE_PLAN_ENABLED", "true")
    monkeypatch.setenv("WHATSAPP_CARE_PLAN_TEMPLATES_APPROVED_VERSION", care.TEMPLATE_VERSION)
    monkeypatch.setenv("WHATSAPP_CARE_PLAN_MODE", "pull")
    # Testes do fluxo "real" (homologado): dry-run desligado; testes de dry-run ligam explicitamente.
    monkeypatch.setenv("WHATSAPP_CARE_PLAN_DRY_RUN", "false")
    monkeypatch.setenv("SMCLICK_READ_API_KEY", SMCLICK_READ_KEY)
    monkeypatch.delenv("ALLOWED_PATIENT_IDS", raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


_WA_TABLES = (
    "wa_care_review_items, wa_care_reports, wa_care_dispatch_events, wa_care_dispatches, "
    "wa_care_schedules, wa_care_consents, wa_care_selections, wa_care_medications, "
    "wa_care_plan_items, wa_care_plans"
)


@pytest.fixture
def engine(tmp_path: Path):
    """SQLite por padrão; Postgres real com WA_CARE_TEST_POSTGRES_URL (banco descartável)."""
    pg_url = (os.environ.get("WA_CARE_TEST_POSTGRES_URL") or "").strip()
    if pg_url:
        eng = create_engine(pg_url, pool_pre_ping=True)
        with eng.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {_WA_TABLES} CASCADE"))
        care.apply_schema(eng, confirm=True)
    else:
        eng = create_engine(f"sqlite:///{tmp_path / 'wa.db'}", connect_args={"check_same_thread": False})
        care.apply_schema(eng)
    previous = getattr(operational_patients, "_engine", None)
    operational_patients.set_engine(eng)
    yield eng
    operational_patients.set_engine(previous)
    eng.dispose()


@pytest.fixture
def client(env, engine, clock):
    app = create_app()
    with TestClient(app) as c:
        yield c


def _ok(resp, code=200):
    assert resp.status_code == code, resp.text
    return resp.json()


def setup_discharge_patient(
    c, pid=P1, *, phone="+5511900000001", priority="POST_DISCHARGE", med_time="12:00", welcome=True
):
    plan = f"CP-SINT-{pid[-4:]}"
    _ok(
        c.put(
            f"/api/v1/whatsapp-care/plans/{plan}",
            headers=WEB,
            json={
                "patient_id": pid,
                "origin": "HOSPITAL_DISCHARGE" if priority == "POST_DISCHARGE" else "PERSONALIZED",
                "status": "ACTIVE",
                "hospitalization_id": f"HOSP-SINT-{pid[-4:]}" if priority == "POST_DISCHARGE" else None,
                "transition_id": f"TR-SINT-{pid[-4:]}" if priority == "POST_DISCHARGE" else None,
                "responsible_professional_id": NURSE,
            },
        )
    )
    _ok(
        c.put(
            f"/api/v1/whatsapp-care/plans/{plan}/items/ITEM-SINT-{pid[-4:]}-A",
            headers=WEB,
            json={
                "care_type": "GUIDANCE",
                "catalog_ref": "hydration",
                "status": "PENDING",
                "patient_content": "beber água ao longo do dia conforme combinado na alta",
                "content_approved_by": NURSE,
            },
        )
    )
    _ok(
        c.put(
            f"/api/v1/whatsapp-care/plans/{plan}/medications/MED-SINT-{pid[-4:]}-1",
            headers=WEB,
            json={
                "official_orientation_ref": f"ORI-SINT-{pid[-4:]}-1",
                "instruction_text": "Medicamento Sintético A 1 comprimido",
                "source": "DISCHARGE_RECONCILIATION",
                "reconciled_by": NURSE,
                "reconciled_at": YESTERDAY,
                "valid_from": YESTERDAY,
                "status": "ACTIVE",
            },
        )
    )
    sel = {"patient_id": pid, "priority": priority, "selected_by": NURSE}
    if priority == "POST_DISCHARGE":
        sel.update(hospitalization_id=f"HOSP-SINT-{pid[-4:]}", transition_id=f"TR-SINT-{pid[-4:]}")
    _ok(c.post("/api/v1/whatsapp-care/selections", headers=WEB, json=sel), 201)
    consent = _ok(
        c.post(
            "/api/v1/whatsapp-care/consents",
            headers=WEB,
            json={
                "patient_id": pid,
                "recipient_role": "PATIENT",
                "recipient_phone_e164": phone,
                "content_scopes": ["CARE_PLAN", "MEDICATION"],
                "consent_evidence": "opt-in verbal registrado na visita de alta (sintético)",
                "identity_verified_by": NURSE,
                "identity_verification_method": "documento conferido presencialmente (sintético)",
            },
        ),
        201,
    )["consent"]
    base = {"patient_id": pid, "care_plan_id": plan, "valid_from": YESTERDAY, "created_by": NURSE}
    med = _ok(
        c.post(
            "/api/v1/whatsapp-care/schedules",
            headers=WEB,
            json={**base, "target_kind": "MEDICATION", "target_id": f"MED-SINT-{pid[-4:]}-1", "local_times": [med_time]},
        ),
        201,
    )["schedule"]
    welcomes = ack_welcome(pid) if welcome else []
    return {"plan": plan, "consent": consent, "med_schedule": med, "welcomes": welcomes}


def ack_welcome(pid, status="DELIVERED"):
    """Mensagem de apresentação (obrigatória antes de qualquer lembrete clínico)."""
    items = care.collect_due(patient_filter=lambda p: p == pid)
    assert items and all(i["message_kind"] == "WELCOME" for i in items), items
    for i in items:
        care.report_status(i["dispatch_id"], {"status": status, "provider_event_id": f"evt-welcome-{i['dispatch_id']}"})
    return items


def _count(engine, table, where="1=1", **params):
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE {where}"), params).scalar()


# ------------------------------------------------------------------ migração / flag / escopos


def test_migration_is_additive_and_outside_boot():
    assert care.MIGRATION_NAME not in durable_readings.MIGRATION_NAMES
    sql = care.migration_sql_path().read_text(encoding="utf-8")
    statements = care._split_sql(sql)
    assert statements
    for stmt in statements:
        head = " ".join(stmt.split()).upper()
        assert head.startswith("CREATE TABLE IF NOT EXISTS") or head.startswith("CREATE INDEX IF NOT EXISTS"), head


def test_apply_schema_refuses_postgres_without_confirm():
    class FakeDialect:
        name = "postgresql"

    class FakeEngine:
        dialect = FakeDialect()

    with pytest.raises(care.CareStoreUnavailable):
        care.apply_schema(FakeEngine())


def test_due_disabled_by_default(engine, clock, monkeypatch):
    monkeypatch.delenv("WHATSAPP_CARE_PLAN_ENABLED", raising=False)
    get_settings.cache_clear()
    assert get_settings().whatsapp_care_plan_enabled is False
    assert get_settings().whatsapp_care_plan_dry_run is True
    with TestClient(create_app()) as c:
        r = c.get("/api/v1/whatsapp-care/due", headers=SMCLICK)
    assert r.status_code == 503
    get_settings.cache_clear()


def test_due_blocked_until_templates_approved(client, env):
    env.setenv("WHATSAPP_CARE_PLAN_TEMPLATES_APPROVED_VERSION", "")
    get_settings.cache_clear()
    r = client.get("/api/v1/whatsapp-care/due", headers=SMCLICK)
    assert r.status_code == 503
    assert "aprovados" in r.json()["detail"]


def test_smclick_read_key_cannot_touch_whatsapp_channel(client):
    hdr = {"X-API-Key": SMCLICK_READ_KEY}
    assert client.get("/api/v1/whatsapp-care/due", headers=hdr).status_code == 403
    assert client.post("/api/v1/whatsapp-care/reports", headers=hdr, json={}).status_code in {403, 422}
    assert client.get("/api/v1/whatsapp-care/due", headers=READ).status_code == 403


def test_scopes_are_separated(client):
    # Web não busca devidos; SM Click não cadastra nem resolve.
    assert client.get("/api/v1/whatsapp-care/due", headers=WEB).status_code == 403
    r = client.post(
        "/api/v1/whatsapp-care/selections", headers=SMCLICK, json={"patient_id": P1, "selected_by": NURSE}
    )
    assert r.status_code == 403
    r = client.post(
        "/api/v1/whatsapp-care/review-items/rev_x/resolve",
        headers=SMCLICK,
        json={"resolved_by": NURSE, "resolution_code": "OK_TEST"},
    )
    assert r.status_code == 403
    assert client.get("/api/v1/whatsapp-care/due").status_code == 401


# ------------------------------------------------------------------ validações


def test_catalog_reference_is_not_an_occurrence_id(client):
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-9",
            headers=WEB,
            json={"patient_id": P1, "origin": "PERSONALIZED", "status": "ACTIVE", "responsible_professional_id": NURSE},
        )
    )
    r = client.put(
        "/api/v1/whatsapp-care/plans/CP-SINT-9/items/001.1",
        headers=WEB,
        json={"care_type": "GUIDANCE", "status": "PENDING"},
    )
    assert r.status_code == 422
    assert "catálogo" in r.json()["detail"]


def test_discharge_plan_requires_official_episode_ids(client):
    r = client.put(
        "/api/v1/whatsapp-care/plans/CP-SINT-8",
        headers=WEB,
        json={"patient_id": P1, "origin": "HOSPITAL_DISCHARGE", "status": "ACTIVE", "responsible_professional_id": NURSE},
    )
    assert r.status_code == 422


def test_consent_requires_identity_verification_and_caregiver_name(client):
    base = {
        "patient_id": P1,
        "recipient_phone_e164": "+5511900000009",
        "content_scopes": ["CARE_PLAN"],
        "consent_evidence": "opt-in sintético",
        "identity_verified_by": NURSE,
    }
    r = client.post(
        "/api/v1/whatsapp-care/consents",
        headers=WEB,
        json={**base, "recipient_role": "PATIENT", "identity_verification_method": ""},
    )
    assert r.status_code == 422
    r = client.post(
        "/api/v1/whatsapp-care/consents",
        headers=WEB,
        json={**base, "recipient_role": "CAREGIVER", "identity_verification_method": "conferido em visita"},
    )
    assert r.status_code == 422


def test_schedule_requires_selection_and_window(client):
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-7",
            headers=WEB,
            json={"patient_id": P1, "origin": "PERSONALIZED", "status": "ACTIVE", "responsible_professional_id": NURSE},
        )
    )
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-7/items/ITEM-SINT-7",
            headers=WEB,
            json={"care_type": "GUIDANCE", "status": "PENDING", "patient_content": "caminhar", "content_approved_by": NURSE},
        )
    )
    body = {
        "patient_id": P1,
        "care_plan_id": "CP-SINT-7",
        "target_kind": "CARE_ITEM",
        "target_id": "ITEM-SINT-7",
        "local_times": ["10:00"],
        "valid_from": YESTERDAY,
        "created_by": NURSE,
    }
    r = client.post("/api/v1/whatsapp-care/schedules", headers=WEB, json=body)
    assert r.status_code == 422 and "selecionado" in r.text
    _ok(client.post("/api/v1/whatsapp-care/selections", headers=WEB, json={"patient_id": P1, "selected_by": NURSE}), 201)
    r = client.post("/api/v1/whatsapp-care/schedules", headers=WEB, json={**body, "local_times": ["22:00"]})
    assert r.status_code == 422 and "janela" in r.text
    _ok(client.post("/api/v1/whatsapp-care/schedules", headers=WEB, json=body), 201)


def test_medication_without_reconciliation_or_prn_never_schedules(client):
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-6",
            headers=WEB,
            json={"patient_id": P1, "origin": "PERSONALIZED", "status": "ACTIVE", "responsible_professional_id": NURSE},
        )
    )
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-6/medications/MED-SINT-6",
            headers=WEB,
            json={
                "official_orientation_ref": "ORI-SINT-6",
                "instruction_text": "Medicamento Sintético B se dor",
                "as_needed": True,
                "source": "PRESCRIPTION",
                "status": "ACTIVE",
            },
        )
    )
    _ok(client.post("/api/v1/whatsapp-care/selections", headers=WEB, json={"patient_id": P1, "selected_by": NURSE}), 201)
    r = client.post(
        "/api/v1/whatsapp-care/schedules",
        headers=WEB,
        json={
            "patient_id": P1,
            "care_plan_id": "CP-SINT-6",
            "target_kind": "MEDICATION",
            "target_id": "MED-SINT-6",
            "local_times": ["09:00"],
            "valid_from": YESTERDAY,
            "created_by": NURSE,
        },
    )
    assert r.status_code == 422
    reasons = " ".join(r.json()["detail"]["blocked_reasons"])
    assert "se necessário" in reasons
    assert "conciliação" in reasons
    assert "vigência" in reasons


def test_unconfirmed_appointment_is_not_a_reminder(client):
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-5",
            headers=WEB,
            json={"patient_id": P1, "origin": "PERSONALIZED", "status": "ACTIVE", "responsible_professional_id": NURSE},
        )
    )
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-5/items/ITEM-SINT-5",
            headers=WEB,
            json={"care_type": "UBS_APPOINTMENT", "status": "PENDING", "patient_content": "consulta na UBS", "content_approved_by": NURSE},
        )
    )
    _ok(client.post("/api/v1/whatsapp-care/selections", headers=WEB, json={"patient_id": P1, "selected_by": NURSE}), 201)
    r = client.post(
        "/api/v1/whatsapp-care/schedules",
        headers=WEB,
        json={
            "patient_id": P1,
            "care_plan_id": "CP-SINT-5",
            "target_kind": "CARE_ITEM",
            "target_id": "ITEM-SINT-5",
            "local_times": ["09:00"],
            "valid_from": YESTERDAY,
            "created_by": NURSE,
        },
    )
    assert r.status_code == 422
    assert "confirmação oficial" in r.text


# ------------------------------------------------------------------ fluxo principal


def test_due_flow_is_idempotent_and_prioritizes_discharge(client, engine):
    setup_discharge_patient(client, P2, phone="+5511900000002", priority="STANDARD")
    ctx = setup_discharge_patient(client, P1)
    _ok(
        client.post(
            "/api/v1/whatsapp-care/schedules",
            headers=WEB,
            json={
                "patient_id": P1,
                "care_plan_id": ctx["plan"],
                "target_kind": "POST_DISCHARGE_CHECK",
                "target_id": ctx["plan"],
                "local_times": ["12:05"],
                "valid_from": YESTERDAY,
                "created_by": NURSE,
            },
        ),
        201,
    )
    first = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert [i["patient_id"] for i in first] == [P1, P1, P2]
    med = first[0]
    assert med["message_kind"] == "MEDICATION_DOSE"
    assert "Medicamento Sintético A 1 comprimido" in med["message_text"]
    assert med["recipient"]["phone_e164"] == "+5511900000001"
    assert med["claim_token"] and med["idempotency_key"].startswith("wa1.")
    assert first[1]["message_kind"] == "POST_DISCHARGE_FOLLOWUP"
    assert {o["code"] for o in med["reply_options"]} >= {"DONE", "DOUBT", "NEED_HELP"}
    # Repetir a busca não duplica nem reentrega o que já foi reivindicado.
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    assert _count(engine, "wa_care_dispatches", "message_kind<>'WELCOME'") == 3


def test_no_consent_means_nothing_due_and_preview_explains(client, engine):
    ctx = setup_discharge_patient(client, P1)
    _ok(client.post(f"/api/v1/whatsapp-care/consents/{ctx['consent']['consent_id']}/revoke", headers=WEB, json={"reason": "teste sintético"}))
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    preview = _ok(client.get(f"/api/v1/whatsapp-care/patients/{P1}/preview", headers=WEB))["preview"]
    assert preview["selected"] is True
    sched = preview["schedules"][0]
    assert sched["eligible"] is False
    assert any("consentimento" in r for r in sched["blocked_reasons"])
    assert "+5511900000001" not in str(preview)


def test_allowed_patient_ids_limit_smclick(client, env):
    setup_discharge_patient(client, P1)
    setup_discharge_patient(client, P2, phone="+5511900000002", priority="STANDARD")
    env.setenv("ALLOWED_PATIENT_IDS", P2)
    get_settings.cache_clear()
    items = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert {i["patient_id"] for i in items} == {P2}


def test_status_receipts_are_monotonic_and_idempotent(client, engine):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    url = f"/api/v1/whatsapp-care/dispatches/{item['dispatch_id']}/status"
    r = _ok(client.post(url, headers=SMCLICK, json={"status": "DELIVERED", "provider_event_id": "evt-sint-2"}))
    assert r["status"] == "DELIVERED" and r["applied"]
    r = _ok(client.post(url, headers=SMCLICK, json={"status": "SENT", "provider_event_id": "evt-sint-1"}))
    assert r["status"] == "DELIVERED" and not r["applied"]  # fora de ordem não regride
    r = _ok(client.post(url, headers=SMCLICK, json={"status": "DELIVERED", "provider_event_id": "evt-sint-2"}))
    assert r["duplicate"] is True
    r = _ok(client.post(url, headers=SMCLICK, json={"status": "FAILED", "provider_event_id": "evt-sint-3"}))
    assert r["status"] == "DELIVERED" and not r["applied"]
    assert _count(engine, "wa_care_dispatches", "message_kind<>'WELCOME'") == 1


def test_failure_goes_to_nurse_and_never_creates_new_dispatch(client, engine, clock):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    r = _ok(
        client.post(
            f"/api/v1/whatsapp-care/dispatches/{item['dispatch_id']}/status",
            headers=SMCLICK,
            json={"status": "FAILED", "provider_event_id": "evt-sint-f1", "error_code": "provider_rejected"},
        )
    )
    assert r["status"] == "FAILED" and r["review_id"]
    clock["now"] = FIXED_NOW + timedelta(minutes=5)
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    assert _count(engine, "wa_care_dispatches", "message_kind<>'WELCOME'") == 1
    reviews = _ok(client.get("/api/v1/whatsapp-care/review-items", headers=WEB))["items"]
    assert [rv["reason_code"] for rv in reviews] == ["DELIVERY_FAILED"]
    # Decisão humana: tentar o MESMO envio.
    _ok(client.post(f"/api/v1/whatsapp-care/dispatches/{item['dispatch_id']}/requeue", headers=WEB, json={"requested_by": NURSE}))
    again = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert [i["dispatch_id"] for i in again] == [item["dispatch_id"]]
    assert again[0]["idempotency_key"] == item["idempotency_key"]


def test_lease_expiry_marks_uncertain_without_blind_resend(client, engine, clock):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    clock["now"] = FIXED_NOW + timedelta(minutes=30)
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    with engine.connect() as conn:
        status = conn.execute(text("SELECT status FROM wa_care_dispatches WHERE dispatch_id=:i"), {"i": item["dispatch_id"]}).scalar()
    assert status == "UNCERTAIN"
    reasons = [rv["reason_code"] for rv in _ok(client.get("/api/v1/whatsapp-care/review-items", headers=WEB))["items"]]
    assert reasons == ["DELIVERY_UNCERTAIN"]


def test_session_closed_does_not_resolve_anything(client):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={"dispatch_id": item["dispatch_id"], "provider_event_id": "rep-sint-1", "report_code": "NEED_HELP"},
        )
    )
    r = _ok(
        client.post(
            f"/api/v1/whatsapp-care/dispatches/{item['dispatch_id']}/status",
            headers=SMCLICK,
            json={"status": "SESSION_CLOSED", "provider_event_id": "evt-sint-close"},
        )
    )
    assert r["applied"] is False
    open_items = _ok(client.get("/api/v1/whatsapp-care/review-items", headers=WEB))["items"]
    assert len(open_items) == 1 and open_items[0]["status"] == "OPEN"


def test_reports_are_self_reports_and_never_complete_items(client, engine):
    ctx = setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    r = _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={
                "dispatch_id": item["dispatch_id"],
                "provider_event_id": "rep-sint-done",
                "report_code": "DONE",
                "declared_respondent_role": "PATIENT",
            },
        )
    )
    assert r["identity_verified"] is False
    assert r["completes_care_item"] is False and r["decision"] == "RECORDED"
    dup = _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={"dispatch_id": item["dispatch_id"], "provider_event_id": "rep-sint-done", "report_code": "DONE"},
        )
    )
    assert dup["duplicate"] is True
    with engine.connect() as conn:
        st = conn.execute(text("SELECT status FROM wa_care_plan_items WHERE care_plan_id=:p"), {"p": ctx["plan"]}).scalar()
        verified = conn.execute(text("SELECT identity_verified FROM wa_care_reports")).scalar()
    assert st == "PENDING"
    assert not verified
    doubt = _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={"dispatch_id": item["dispatch_id"], "provider_event_id": "rep-sint-doubt", "report_code": "DOUBT"},
        )
    )
    assert doubt["decision"] == "HUMAN_REVIEW"
    assert "Não posso orientar mudança de remédio" in doubt["suggested_reply_text"]


def test_unwell_pauses_routine_until_nurse_resumes(client, engine, clock):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    r = _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={"dispatch_id": item["dispatch_id"], "provider_event_id": "rep-sint-unwell", "report_code": "UNWELL"},
        )
    )
    assert r["routine"] == "PAUSED_UNTIL_REVIEW" and r["decision"] == "HUMAN_REVIEW"
    # Novo horário no dia seguinte: nada sai enquanto a enfermeira não decide.
    clock["now"] = FIXED_NOW + timedelta(days=1)
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    review_id = r["review_id"]
    assert client.post(
        f"/api/v1/whatsapp-care/review-items/{review_id}/resolve",
        headers=SMCLICK,
        json={"resolved_by": "BOT", "resolution_code": "AUTO"},
    ).status_code == 403
    res = _ok(
        client.post(
            f"/api/v1/whatsapp-care/review-items/{review_id}/resolve",
            headers=WEB,
            json={"resolved_by": NURSE, "resolution_code": "CONTATO_FEITO", "resume_routine": True},
        )
    )
    assert res["review"]["routine_resumed"] is True
    assert len(_ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]) == 1


def test_wrong_number_suspends_channel_and_requires_new_consent(client):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    r = _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={"dispatch_id": item["dispatch_id"], "provider_event_id": "rep-sint-wrong", "report_code": "WRONG_NUMBER"},
        )
    )
    assert r["routine"] == "SUSPENDED_NEEDS_NEW_CONSENT"
    res = client.post(
        f"/api/v1/whatsapp-care/review-items/{r['review_id']}/resolve",
        headers=WEB,
        json={"resolved_by": NURSE, "resolution_code": "VERIFICAR", "resume_routine": True},
    )
    assert res.status_code == 409


def test_prescription_change_invalidates_schedule_and_queue(client, engine, clock):
    ctx = setup_discharge_patient(client, P1)
    clock["now"] = FIXED_NOW - timedelta(minutes=10)  # 11:50 BRT: horário 12:00 já na janela de antecedência
    with engine.begin() as conn:
        care._materialize(conn, clock["now"], timedelta(minutes=60), timedelta(minutes=15))
    assert _count(engine, "wa_care_dispatches", "status='PENDING'") == 1
    r = _ok(
        client.put(
            f"/api/v1/whatsapp-care/plans/{ctx['plan']}/medications/MED-SINT-0001-1",
            headers=WEB,
            json={
                "official_orientation_ref": "ORI-SINT-0001-1",
                "instruction_text": "Medicamento Sintético A meio comprimido",
                "source": "DISCHARGE_RECONCILIATION",
                "reconciled_by": NURSE,
                "reconciled_at": YESTERDAY,
                "valid_from": YESTERDAY,
                "status": "ACTIVE",
            },
        )
    )
    assert r["medication"]["schedules_invalidated"] == [ctx["med_schedule"]["schedule_id"]]
    assert _count(engine, "wa_care_dispatches", "status='CANCELLED'") == 1
    assert _count(engine, "wa_care_schedules", "status='NEEDS_REVIEW'") == 1
    clock["now"] = FIXED_NOW
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []


def test_plan_completion_stops_reminders(client, engine):
    ctx = setup_discharge_patient(client, P1)
    _ok(
        client.put(
            f"/api/v1/whatsapp-care/plans/{ctx['plan']}",
            headers=WEB,
            json={
                "patient_id": P1,
                "origin": "HOSPITAL_DISCHARGE",
                "status": "COMPLETED",
                "hospitalization_id": "HOSP-SINT-0001",
                "transition_id": "TR-SINT-0001",
                "responsible_professional_id": NURSE,
                "plan_version": 2,
            },
        )
    )
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []


def test_duplicate_official_orientation_across_plans_is_conflict(client):
    setup_discharge_patient(client, P1)
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-OUTRO",
            headers=WEB,
            json={"patient_id": P1, "origin": "PERSONALIZED", "status": "ACTIVE", "responsible_professional_id": NURSE},
        )
    )
    _ok(
        client.put(
            "/api/v1/whatsapp-care/plans/CP-SINT-OUTRO/medications/MED-SINT-DUP",
            headers=WEB,
            json={
                "official_orientation_ref": "ORI-SINT-0001-1",
                "instruction_text": "Medicamento Sintético A 1 comprimido",
                "source": "PRESCRIPTION",
                "reconciled_by": NURSE,
                "reconciled_at": YESTERDAY,
                "valid_from": YESTERDAY,
                "status": "ACTIVE",
            },
        )
    )
    r = client.post(
        "/api/v1/whatsapp-care/schedules",
        headers=WEB,
        json={
            "patient_id": P1,
            "care_plan_id": "CP-SINT-OUTRO",
            "target_kind": "MEDICATION",
            "target_id": "MED-SINT-DUP",
            "local_times": ["18:00"],
            "valid_from": YESTERDAY,
            "created_by": NURSE,
        },
    )
    assert r.status_code == 409


def test_caregiver_message_uses_authorized_name(client):
    ctx = setup_discharge_patient(client, P1)
    _ok(client.post(f"/api/v1/whatsapp-care/consents/{ctx['consent']['consent_id']}/revoke", headers=WEB, json={"reason": "troca sintética"}))
    _ok(
        client.post(
            "/api/v1/whatsapp-care/consents",
            headers=WEB,
            json={
                "patient_id": P1,
                "recipient_role": "CAREGIVER",
                "recipient_phone_e164": "+5511900000011",
                "authorized_patient_name": "Pessoa Sintética",
                "content_scopes": ["MEDICATION"],
                "consent_evidence": "opt-in do cuidador registrado (sintético)",
                "identity_verified_by": NURSE,
                "identity_verification_method": "vínculo conferido pela equipe (sintético)",
            },
        ),
        201,
    )
    items = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert len(items) == 1
    assert items[0]["recipient"]["role"] == "CAREGIVER"
    assert "Pessoa Sintética" in items[0]["message_text"]


# ------------------------------------------------------------------ push (adaptador)


def test_push_dry_run_never_calls_provider(client, env, engine):
    setup_discharge_patient(client, P1)
    env.setenv("WHATSAPP_CARE_PLAN_MODE", "push")
    env.setenv("WHATSAPP_CARE_PLAN_DRY_RUN", "true")
    get_settings.cache_clear()
    assert client.get("/api/v1/whatsapp-care/due", headers=SMCLICK).status_code == 503
    r = _ok(client.post("/api/v1/whatsapp-care/push/run", headers=ADMIN))
    assert r["dry_run"] is True and r["processed"] == 1
    assert _count(engine, "wa_care_dispatches", "status='DRY_RUN'") == 1
    assert client.post("/api/v1/whatsapp-care/push/run", headers=SMCLICK).status_code == 403


def test_push_requires_flag(client, env):
    env.setenv("WHATSAPP_CARE_PLAN_MODE", "push")
    env.setenv("WHATSAPP_CARE_PLAN_ENABLED", "false")
    get_settings.cache_clear()
    assert client.post("/api/v1/whatsapp-care/push/run", headers=ADMIN).status_code == 503


def test_push_adapter_with_mock_transport(client, env, engine):
    setup_discharge_patient(client, P1)
    setup_discharge_patient(client, P2, phone="+5511900000002", priority="STANDARD")
    env.setenv("WHATSAPP_CARE_PLAN_MODE", "push")
    env.setenv("WHATSAPP_CARE_PLAN_DRY_RUN", "false")
    get_settings.cache_clear()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = request.read().decode()
        if "+5511900000002" in body:
            raise httpx.ReadTimeout("timeout sintético", request=request)
        return httpx.Response(200, json={"id": "smc-sint-1"})

    adapter = push.SmClickPushAdapter("https://smclick.invalid/send", "token-sintetico", transport=httpx.MockTransport(handler))
    result = push.run_push_cycle(settings=get_settings(), adapter=adapter)
    statuses = sorted(r["status"] for r in result["results"])
    assert statuses == ["SENT", "UNCERTAIN"]
    assert all(req.headers["Idempotency-Key"].startswith("wa1.") for req in seen)
    assert _count(engine, "wa_care_dispatches", "provider_message_id='smc-sint-1'") == 1
    assert _count(engine, "wa_care_review_items", "reason_code='DELIVERY_UNCERTAIN'") == 1


def test_push_adapter_refuses_insecure_config():
    with pytest.raises(push.FeatureDisabled):
        push.SmClickPushAdapter("http://smclick.invalid", "t")
    with pytest.raises(push.FeatureDisabled):
        push.SmClickPushAdapter("https://smclick.invalid", "")


def test_status_endpoint_reports_gate(client, env):
    env.setenv("WHATSAPP_CARE_PLAN_DRY_RUN", "true")
    get_settings.cache_clear()
    body = _ok(client.get("/api/v1/whatsapp-care/status", headers=ADMIN))
    assert body["schema_ready"] is True and body["gate"] == "open" and body["dry_run"] is True


def test_phone_and_clinical_text_are_encrypted_at_rest(client, engine, monkeypatch):
    import secrets as _secrets

    from app.security import field_crypto

    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", _secrets.token_hex(32))
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY_ID", "t1")
    monkeypatch.setenv("FIELD_BLIND_INDEX_KEY", _secrets.token_hex(32))
    monkeypatch.delenv("FIELD_ENCRYPTION_KEYS", raising=False)
    field_crypto.reset_cache()
    try:
        setup_discharge_patient(client, P1)
        with engine.connect() as conn:
            phone = conn.execute(text("SELECT recipient_phone_enc FROM wa_care_consents")).scalar()
            index = conn.execute(text("SELECT recipient_phone_index FROM wa_care_consents")).scalar()
            ins = conn.execute(text("SELECT instruction_enc FROM wa_care_medications")).scalar()
        assert phone.startswith("enc1:") and "+55119" not in phone
        assert index.startswith("bi1.")
        assert ins.startswith("enc1:") and "Sintético" not in ins
        # patient_id pseudonimizado em todas as tabelas do canal.
        with engine.connect() as conn:
            for table in ("wa_care_plans", "wa_care_selections", "wa_care_consents", "wa_care_schedules", "wa_care_dispatches"):
                row = dict(conn.execute(text(f"SELECT * FROM {table}")).mappings().first())
                assert row["patient_ref"].startswith("bi1."), table
                assert P1 not in str(row), table
        items = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
        assert items[0]["recipient"]["phone_e164"] == "+5511900000001"
        assert "Medicamento Sintético A" in items[0]["message_text"]
    finally:
        monkeypatch.delenv("FIELD_ENCRYPTION_KEY", raising=False)
        monkeypatch.delenv("FIELD_BLIND_INDEX_KEY", raising=False)
        field_crypto.reset_cache()


# ------------------------------------------------------------------ decisões Next2U 10/12/2026


def test_welcome_precedes_any_clinical_message(client, engine):
    setup_discharge_patient(client, P1, welcome=False)
    first = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert [i["message_kind"] for i in first] == ["WELCOME"]
    msg = first[0]["message_text"]
    assert msg.startswith("Next2U:") and "192" in msg and "SAIR" in msg
    assert first[0]["meta_template"]["name"] == "next2u_welcome_patient_v1"
    # Enquanto a apresentação não for confirmada, nenhum lembrete clínico sai.
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    _ok(
        client.post(
            f"/api/v1/whatsapp-care/dispatches/{first[0]['dispatch_id']}/status",
            headers=SMCLICK,
            json={"status": "DELIVERED", "provider_event_id": "evt-sint-welcome"},
        )
    )
    nxt = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert [i["message_kind"] for i in nxt] == ["MEDICATION_DOSE"]
    assert nxt[0]["meta_template"]["language"] == "pt_BR"
    assert nxt[0]["meta_template"]["category"] == "UTILITY"


def test_failed_welcome_blocks_clinical_until_nurse(client, engine):
    setup_discharge_patient(client, P1, welcome=False)
    ack_welcome(P1, status="FAILED")
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    assert _count(engine, "wa_care_review_items", "reason_code='DELIVERY_FAILED' AND status='OPEN'") == 1


def test_pull_dry_run_builds_message_without_sendable_phone(client, env, engine):
    env.setenv("WHATSAPP_CARE_PLAN_DRY_RUN", "true")
    get_settings.cache_clear()
    setup_discharge_patient(client, P1, welcome=False)
    body = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))
    assert body["dry_run"] is True
    item = body["items"][0]
    assert item["dry_run"] is True and item["claim_token"] is None
    assert item["recipient"]["phone_e164"] != "+5511900000001" and "*" in item["recipient"]["phone_e164"]
    assert "SAIR" in item["message_text"]
    assert _count(engine, "wa_care_dispatches", "status='DRY_RUN'") == 1
    # Item dry-run é terminal: não aceita recibo de envio.
    r = client.post(
        f"/api/v1/whatsapp-care/dispatches/{item['dispatch_id']}/status",
        headers=SMCLICK,
        json={"status": "SENT", "provider_event_id": "evt-sint-dry"},
    )
    assert r.status_code in (200, 409)
    assert _count(engine, "wa_care_dispatches", "status='SENT'") == 0
    # A apresentação em dry-run libera o fluxo clínico também em dry-run (homologação ponta a ponta).
    nxt = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert [i["message_kind"] for i in nxt] == ["MEDICATION_DOSE"] and nxt[0]["dry_run"] is True


def test_sair_keyword_revokes_consent(client, engine):
    ctx = setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    r = _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={"dispatch_id": item["dispatch_id"], "provider_event_id": "rep-sint-sair", "keyword": " sair "},
        )
    )
    assert r["report_code"] == "OPT_OUT"
    assert "não vai mais receber" in r["suggested_reply_text"].lower()
    assert _count(engine, "wa_care_consents", "consent_id=:c AND status='REVOKED'", c=ctx["consent"]["consent_id"]) == 1
    clock_items = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert clock_items == []


def test_unwell_is_urgent_and_points_to_samu(client):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    r = _ok(
        client.post(
            "/api/v1/whatsapp-care/reports",
            headers=SMCLICK,
            json={"dispatch_id": item["dispatch_id"], "provider_event_id": "rep-sint-unwell2", "report_code": "UNWELL"},
        )
    )
    assert r["urgent"] is True and "192" in r["suggested_reply_text"]
    reviews = _ok(client.get("/api/v1/whatsapp-care/review-items", headers=WEB))["items"]
    assert reviews[0]["urgent"] is True and reviews[0]["patient_id"] == P1


def test_patient_text_rejects_links_and_long_text(client):
    setup_discharge_patient(client, P1)
    base = "/api/v1/whatsapp-care/plans/CP-SINT-0001/items/ITEM-SINT-0001-B"
    payload = {"care_type": "GUIDANCE", "catalog_ref": "hydration", "status": "PENDING", "content_approved_by": NURSE}
    r = client.put(base, headers=WEB, json={**payload, "patient_content": "veja em https://exemplo.invalid"})
    assert r.status_code == 422 and "link" in r.text
    r = client.put(base, headers=WEB, json={**payload, "patient_content": "x" * 301})
    assert r.status_code == 422


def test_retention_purges_old_operational_data(client, engine, clock):
    ctx = setup_discharge_patient(client, P1)
    _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))
    _ok(client.post(f"/api/v1/whatsapp-care/consents/{ctx['consent']['consent_id']}/revoke", headers=WEB, json={"reason": "teste sintético"}))
    assert client.post("/api/v1/whatsapp-care/retention/run", headers=WEB).status_code == 403
    clock["now"] = FIXED_NOW + timedelta(days=91)
    dry = _ok(client.post("/api/v1/whatsapp-care/retention/run", headers=ADMIN))
    assert dry["applied"] is False and dry["dispatches"] >= 1 and dry["consent_contacts"] == 1
    before = _count(engine, "wa_care_dispatches")
    assert before >= 1
    done = _ok(client.post("/api/v1/whatsapp-care/retention/run?apply=true", headers=ADMIN))
    assert done["applied"] is True
    open_refs = _count(engine, "wa_care_review_items", "status='OPEN'")
    assert _count(engine, "wa_care_dispatches") <= open_refs
    with engine.connect() as conn:
        phone = conn.execute(text("SELECT recipient_phone_enc FROM wa_care_consents")).scalar()
        evidence = conn.execute(text("SELECT consent_evidence FROM wa_care_consents")).scalar()
    assert phone == "REMOVIDO" and evidence  # prova do consentimento permanece


def test_scoped_due_claim_never_materializes_or_expires_unselected_patient(client, engine):
    setup_discharge_patient(client, P1, welcome=False)
    setup_discharge_patient(client, P2, phone="+5511900000002", welcome=False)
    path = "/api/v1/whatsapp-care/due/scoped"
    result = _ok(client.post(path, headers=SMCLICK, json={"patient_ids": [P1]}))
    assert result["items"] and {i["patient_id"] for i in result["items"]} == {P1}
    assert _count(engine, "wa_care_dispatches", "patient_ref=:p", p=care.patient_ref(P2)) == 0
    other = _ok(client.post(path, headers=SMCLICK, json={"patient_ids": [P2]}))["items"][0]
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE wa_care_dispatches SET lease_until=:lease WHERE dispatch_id=:did"),
            {"lease": YESTERDAY, "did": other["dispatch_id"]},
        )
    _ok(client.post(path, headers=SMCLICK, json={"patient_ids": [P1]}))
    assert _count(engine, "wa_care_dispatches", "dispatch_id=:did AND status='CLAIMED'",
                  did=other["dispatch_id"]) == 1
    assert _count(engine, "wa_care_review_items", "dispatch_id=:did", did=other["dispatch_id"]) == 0


def test_scoped_due_rejects_empty_and_out_of_scope_lists(client, env, engine):
    env.setenv("ALLOWED_PATIENT_IDS", P1)
    get_settings.cache_clear()
    path = "/api/v1/whatsapp-care/due/scoped"
    assert client.post(path, headers=SMCLICK, json={"patient_ids": []}).status_code == 422
    assert client.post(path, headers=SMCLICK, json={"patient_ids": [P1, P2]}).status_code == 403
    assert _count(engine, "wa_care_dispatches") == 0


def test_medication_trigger_through_core_and_mock_smclick(client, engine, tmp_path):
    import json

    from app.connectors.smclick_care import executor, store
    from app.connectors.smclick_care.config import ConnectorSettings
    from app.connectors.smclick_care.core_client import CoreClient
    from app.connectors.smclick_care.smclick_api import SmClickApi

    phone1, phone2 = "+5511900000001", "+5511900000002"
    setup_discharge_patient(client, P1, phone=phone1)
    setup_discharge_patient(client, P2, phone=phone2)
    sent = []
    instance = "00000000-0000-4000-8000-0000000000aa"

    def core_transport(request):
        reply = client.request(
            request.method, request.url.raw_path.decode(), content=request.content,
            headers={"X-API-Key": request.headers["X-API-Key"], "Content-Type": "application/json"},
        )
        return httpx.Response(reply.status_code, content=reply.content)

    def smc_transport(request):
        if request.url.path == f"/instances/{instance}/templates/":
            return httpx.Response(200, json={"status": True, "data": [
                {"id": name, "name": name, "category": "UTILITY", "lang": "pt_BR", "status": "APPROVED"}
                for name in executor.EXPECTED_TEMPLATES
            ]})
        assert request.method == "POST" and request.url.path == "/instances/messages"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"status": True})

    queue = store.Store.from_url(f"sqlite:///{tmp_path / 'connector-isolated.db'}")
    queue.apply_schema()
    settings = ConnectorSettings(
        enabled=True, dry_run=False, patient_allowlist=frozenset({P1}),
        database_url="sqlite:///:memory:", core_base_url="https://core.invalid",
        core_api_key=SMCLICK["X-API-Key"], smclick_api_token="fictitious",
        smclick_instance_id=instance, webhook_secret="s" * 48,
    )
    cc = CoreClient("https://core.invalid", settings.core_api_key, transport=httpx.MockTransport(core_transport))
    smc = SmClickApi("https://smclick.invalid", "fictitious", instance, transport=httpx.MockTransport(smc_transport))
    for _ in range(2):
        result = executor.run_once(settings, core=cc, smc=smc, store=queue, now=FIXED_NOW)
        assert result.get("stopped") is None
    assert len(sent) == 1
    assert sent[0]["content"]["telephone"] == phone1.removeprefix("+")
    assert sent[0]["content"]["template_id"] == "next2u_medication_dose_patient_v1"
    assert _count(engine, "wa_care_dispatches", "patient_ref=:p AND message_kind='MEDICATION_DOSE'",
                  p=care.patient_ref(P2)) == 0
