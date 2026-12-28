"""Agrupamento de lembretes por horário, limite por horários distintos e retry diferido."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import text

from tests.test_whatsapp_care_plan import (  # noqa: F401
    FIXED_NOW,
    NURSE,
    P1,
    SMCLICK,
    WEB,
    YESTERDAY,
    _count,
    _ok,
    ack_welcome,
    client,
    clock,
    engine,
    env,
    setup_discharge_patient,
)
from app.services import whatsapp_care as care


def _add_medication(c, plan, med_id, instruction, times):
    _ok(
        c.put(
            f"/api/v1/whatsapp-care/plans/{plan}/medications/{med_id}",
            headers=WEB,
            json={
                "official_orientation_ref": f"ORI-{med_id}",
                "instruction_text": instruction,
                "source": "DISCHARGE_RECONCILIATION",
                "reconciled_by": NURSE,
                "reconciled_at": YESTERDAY,
                "valid_from": YESTERDAY,
                "status": "ACTIVE",
            },
        )
    )
    return _ok(
        c.post(
            "/api/v1/whatsapp-care/schedules",
            headers=WEB,
            json={
                "patient_id": P1,
                "care_plan_id": plan,
                "target_kind": "MEDICATION",
                "target_id": med_id,
                "local_times": times,
                "valid_from": YESTERDAY,
                "created_by": NURSE,
            },
        ),
        201,
    )["schedule"]


def test_same_hour_medications_share_one_due_message(client, engine):
    ctx = setup_discharge_patient(client, P1, med_time="12:00")
    _add_medication(client, ctx["plan"], "MED-SINT-0001-2", "Medicamento Sintético B 1 comprimido", ["12:00"])
    items = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    meds = [i for i in items if i["message_kind"] == "MEDICATION_DOSE"]
    assert len(meds) == 1
    content = meds[0]["meta_template"]["variables"]["conteudo"]
    assert "Medicamento Sintético A 1 comprimido" in content
    assert "Medicamento Sintético B 1 comprimido" in content
    assert meds[0]["meta_template"]["name"] == "next2u_medication_dose_patient_v1"
    assert "conteudo" in meds[0]["meta_template"]["variables"]
    assert "Medicamento Sintético A" in meds[0]["message_text"]
    assert "Medicamento Sintético B" in meds[0]["message_text"]
    assert _count(engine, "wa_care_dispatches", "message_kind='MEDICATION_DOSE'") == 1


def test_eight_medications_two_slots_do_not_exceed_daily_limit(client, engine):
    ctx = setup_discharge_patient(client, P1, med_time="12:00")
    for i in range(2, 6):
        _add_medication(client, ctx["plan"], f"MED-SINT-0001-{i}", f"Medicamento Sintético {i}", ["12:00"])
    for i in range(6, 9):
        _add_medication(client, ctx["plan"], f"MED-SINT-0001-{i}", f"Medicamento Sintético {i}", ["20:00"])
    with engine.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM wa_care_schedules WHERE status='ACTIVE'")).scalar()
    assert int(n) == 8
    peak = care.max_distinct_reminder_times_per_day(
        [
            {"local_times": "12:00", "days_of_week": "1,2,3,4,5,6,7"},
            {"local_times": "20:00", "days_of_week": "1,2,3,4,5,6,7"},
        ]
    )
    assert peak == 2


def test_seventh_distinct_hour_still_hits_conservative_limit(client):
    ctx = setup_discharge_patient(client, P1, med_time="12:00")
    hours = ["13:00", "14:00", "15:00", "16:00", "17:00"]
    for i, hour in enumerate(hours, start=2):
        _add_medication(client, ctx["plan"], f"MED-SINT-LIM-{i}", f"Remedio Limite {i}", [hour])
    _ok(
        client.put(
            f"/api/v1/whatsapp-care/plans/{ctx['plan']}/medications/MED-SINT-LIM-7",
            headers=WEB,
            json={
                "official_orientation_ref": "ORI-LIM-7",
                "instruction_text": "Remedio Limite 7",
                "source": "DISCHARGE_RECONCILIATION",
                "reconciled_by": NURSE,
                "reconciled_at": YESTERDAY,
                "valid_from": YESTERDAY,
                "status": "ACTIVE",
            },
        )
    )
    seventh = client.post(
        "/api/v1/whatsapp-care/schedules",
        headers=WEB,
        json={
            "patient_id": P1,
            "care_plan_id": ctx["plan"],
            "target_kind": "MEDICATION",
            "target_id": "MED-SINT-LIM-7",
            "local_times": ["18:00"],
            "valid_from": YESTERDAY,
            "created_by": NURSE,
        },
    )
    assert seventh.status_code == 422, seventh.text
    assert "horários/dia" in seventh.text


def test_deferred_same_recipient_returns_dispatch_to_pending(client, engine, clock):
    setup_discharge_patient(client, P1)
    item = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"][0]
    deferred = _ok(
        client.post(
            f"/api/v1/whatsapp-care/dispatches/{item['dispatch_id']}/status",
            headers=SMCLICK,
            json={
                "status": "FAILED",
                "provider_event_id": "evt-sint-deferred-1",
                "error_code": "deferred_same_recipient",
            },
        )
    )
    assert deferred["status"] == "PENDING"
    assert deferred["applied"] is True
    assert _count(engine, "wa_care_review_items", "reason_code='DELIVERY_FAILED'") == 0
    # Ainda dentro da janela de 15 min: não reivindica de novo.
    assert _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"] == []
    clock["now"] = FIXED_NOW + timedelta(minutes=16)
    again = _ok(client.get("/api/v1/whatsapp-care/due", headers=SMCLICK))["items"]
    assert [i["dispatch_id"] for i in again] == [item["dispatch_id"]]
    assert again[0]["idempotency_key"] == item["idempotency_key"]
