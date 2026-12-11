"""Central Operacional como fonte oficial das consultas (015): confirmar, remarcar e cancelar consulta/visita do
plano e os lembretes do WhatsApp que seguem a consulta vigente. Só dados sintéticos; nenhuma chamada de rede."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.api_server import app
from src.ops import central_commands as cc
from src.ops import central_store as cs
from src.ops import operational_patients as op
from src.ops.operational_patients import TerritoryScope

client = TestClient(app)
READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
WRITE = {"X-API-Key": "ht_care_write_test_key_32chars_token"}
T_A1 = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-1"}
T_B = {"municipality_id": "mun-b", "ubs_id": "ubs-9", "microarea_id": "ma-1"}
ACTOR = "web:prof-sint-1"
BRT = timezone(timedelta(hours=-3))
NURSE = "PROF-SINT-ENF01"

_ENROLLMENTS = """CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, programs TEXT,
 diseases TEXT, is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, created_at TEXT, updated_at TEXT)"""

_N = iter(range(100_000))


def corr() -> str:
    return f"corr-apt-{next(_N)}"


@pytest.fixture
def db(tmp_path):
    from app.services import whatsapp_care as care

    engine = create_engine(f"sqlite:///{tmp_path / 'consultas.db'}")
    cs.apply_schema(engine)
    care.apply_schema(engine)
    cs.apply_appointment_schema(engine)
    cs.apply_appointment_schema(engine)  # idempotente
    with engine.begin() as conn:
        conn.execute(text(_ENROLLMENTS))
        for pid, t in (("PAT-A", T_A1), ("PAT-D", T_B)):
            conn.execute(text("INSERT INTO enrollments (patient_id, display_name, programs, is_demo, municipality_id, ubs_id, microarea_id) "
                              "VALUES (:p, :n, '[]', 1, :m, :u, :a)"),
                         {"p": pid, "n": f"Sintético {pid}", "m": t["municipality_id"], "u": t["ubs_id"], "a": t["microarea_id"]})
    op.set_engine(engine)
    try:
        yield engine
    finally:
        op.reset_engine()


def _cmd(**kw):
    base = {"actor_ref": ACTOR, "territories": [T_A1], "correlation_id": corr()}
    base.update(kw)
    return base


def _plan(status="ACTIVE", care_type="UBS_APPOINTMENT", patient="PAT-A", territories=None):
    r = cc.create_care_plan(_cmd(patient_id=patient, status=status, items=[{"care_type": care_type}],
                                 territories=territories or [T_A1]))
    plan = _read(r["care_plan_id"], territories or [T_A1])
    return plan["care_plan_id"], plan["items"][0]["care_plan_item_id"], plan["version"]


def _read(plan_id, territories=None):
    items, _ = cs.list_care_plans([TerritoryScope(**t) for t in (territories or [T_A1])], care_plan_id=plan_id)
    return items[0]


def _at(days: int, hh: int = 10, mm: int = 30) -> datetime:
    day = datetime.now(BRT).date() + timedelta(days=days)
    return datetime.combine(day, time(hh, mm), tzinfo=BRT)


def _enable_whatsapp(engine, patient="PAT-A"):
    from app.services import whatsapp_care as care

    care.select_patient({"patient_id": patient, "priority": "STANDARD", "selected_by": NURSE}, "test", engine=engine)
    return care.grant_consent({
        "patient_id": patient, "recipient_role": "PATIENT", "recipient_phone_e164": "+5511900000077", "content_scopes": ["CARE_PLAN"],
        "consent_evidence": "opt-in sintético", "identity_verified_by": NURSE, "identity_verification_method": "documento (sintético)",
    }, "test", engine=engine)


def _item_row(engine, item_id):
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT * FROM wa_care_plan_items WHERE care_plan_item_id=:i"), {"i": item_id}).mappings().first())


def _schedules(engine, item_id):
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text("SELECT * FROM wa_care_schedules WHERE target_id=:i ORDER BY created_at"),
                                              {"i": item_id}).mappings()]


def _drain(engine, now):
    """Simula o SM Click: busca devidos (claim) e confirma SENT. Devolve as mensagens."""
    from app.services import whatsapp_care as care

    out = []
    for d in care.collect_due(now=now, claim=True, engine=engine):
        care.report_status(d["dispatch_id"], {"status": "SENT", "provider_event_id": f"evt-{d['dispatch_id']}"}, engine=engine)
        out.append(d)
    return out


# --------------------------------------------------------------------------- schema


def test_migration_015_is_additive_and_ready(db):
    assert cs.appointment_schema_ready(db)
    with db.connect() as conn:
        cols = {c["name"] for c in __import__("sqlalchemy").inspect(conn).get_columns("wa_care_plan_items")}
    assert set(cs.APPOINTMENT_COLUMNS) <= cols and "official_event_id" in cols


def test_without_015_command_is_unavailable(tmp_path):
    from app.services import whatsapp_care as care

    engine = create_engine(f"sqlite:///{tmp_path / 'sem015.db'}")
    cs.apply_schema(engine)
    care.apply_schema(engine)
    with pytest.raises(op.OperationalDbUnavailable):
        cc.appointment_command("cp_x", "cp_x:i1", _cmd(command="CONFIRM", expected_version=1, scheduled_at=_at(3).isoformat(),
                                                        location="UBS Sintética"), engine=engine)
    with engine.connect() as conn:
        assert not cs.appointment_schema_ready_conn(conn)


# --------------------------------------------------------------------------- confirmar


def test_confirm_records_official_event_default_text_and_schedule(db):
    from app.services import whatsapp_care as care

    plan_id, item_id, v = _plan()
    _enable_whatsapp(db)
    at = _at(3)
    r = cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=at.isoformat(),
                                                      location="UBS Sintética Centro", reminder_times=["09:00"], note="Paciente avisado."))
    assert r["status"] == "CONFIRMED" and r["event_revision"] == 1 and r["version"] == v + 1 and r["replayed"] is False
    assert r["blocked_reasons"] == []
    row = _item_row(db, item_id)
    assert row["official_event_id"].startswith("central-apt-") and row["event_confirmed_at"]
    assert care.parse_ts(row["event_scheduled_at"]) == at.astimezone(timezone.utc)
    assert row["event_state"] == "CONFIRMED" and row["event_recorded_by"] == ACTOR and row["status"] == "PENDING"
    # Texto padrão ao paciente, aprovado por quem confirmou.
    assert care._open(row["patient_content_enc"], f"wa_care_plan_items.patient_content:{item_id}") == "Consulta na UBS"
    assert row["content_approved_by"] == ACTOR and row["content_approved_at"]
    scheds = _schedules(db, item_id)
    assert len(scheds) == 1 and scheds[0]["status"] == "ACTIVE" and scheds[0]["local_times"] == "09:00"
    assert care.parse_ts(scheds[0]["valid_until"]) == at.astimezone(timezone.utc)
    # Só a partir do dia anterior (00:00 BRT).
    assert care.parse_ts(scheds[0]["valid_from"]).astimezone(BRT).date() == (at - timedelta(days=1)).date()
    p = _read(plan_id)
    it = p["items"][0]
    assert it["event_state"] == "CONFIRMED" and it["event_revision"] == 1 and it["event_location"] == "UBS Sintética Centro"
    assert it["event_when_text"] == f"{at:%d/%m/%Y} às 10:30, UBS Sintética Centro"
    assert care.parse_ts(it["event_scheduled_at"]) == at.astimezone(timezone.utc)
    ev = [e for e in p["events"] if e["action"] == "APPOINTMENT_CONFIRMED"]
    assert ev and ev[0]["note"] == "Paciente avisado." and ev[0]["reason_code"] == "UBS_APPOINTMENT"


def test_confirm_with_protocol_and_acs_visit_text(db):
    from app.services import whatsapp_care as care

    plan_id, item_id, v = _plan(care_type="ACS_VISIT")
    cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(2).isoformat(),
                                                  location="Domicílio do paciente", protocol="SISREG-2026-000123"))
    row = _item_row(db, item_id)
    assert row["official_event_id"] == "SISREG-2026-000123"
    assert care._open(row["patient_content_enc"], f"wa_care_plan_items.patient_content:{item_id}") == "Visita domiciliar da UBS"


def test_confirm_keeps_already_approved_text(db):
    from app.services import whatsapp_care as care

    plan_id, item_id, v = _plan()
    with db.begin() as conn:
        conn.execute(text("UPDATE wa_care_plan_items SET patient_content_enc='consulta de retorno', content_approved_by='PROF-X', "
                          "content_approved_at='2026-12-01T10:00:00+00:00' WHERE care_plan_item_id=:i"), {"i": item_id})
    cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(4).isoformat(), location="UBS"))
    row = _item_row(db, item_id)
    assert care._open(row["patient_content_enc"], f"wa_care_plan_items.patient_content:{item_id}") == "consulta de retorno"
    assert row["content_approved_by"] == "PROF-X"


def test_patient_without_whatsapp_consent_is_recorded_with_blocked_reasons(db):
    plan_id, item_id, v = _plan(status="DRAFT")
    r = cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat(),
                                                      location="UBS", reminder_times=["09:00"]))
    assert r["status"] == "CONFIRMED"
    assert set(r["blocked_reasons"]) == {"PLAN_NOT_ACTIVE", "PATIENT_NOT_SELECTED", "NO_WHATSAPP_CONSENT"}
    assert len(_schedules(db, item_id)) == 1  # agenda criada: lembrete sai quando o canal for liberado
    r2 = cc.appointment_command(plan_id, item_id, _cmd(command="RESCHEDULE", expected_version=r["version"], expected_revision=1,
                                                       scheduled_at=_at(5).isoformat(), location="UBS"))
    assert "NO_REMINDER_TIMES" in r2["blocked_reasons"]


def test_confirm_validation_and_conflicts(db):
    plan_id, item_id, v = _plan()
    for bad in ({"scheduled_at": "2026-12-20T10:00:00"},  # sem fuso
                {"scheduled_at": (datetime.now(BRT) - timedelta(hours=1)).isoformat()},  # passado
                {"location": "veja www.golpe.com"},  # link
                {"protocol": "001.2"},  # referência de catálogo
                {"reminder_times": ["25:00"]},
                {"reminder_times": ["06:00"]}):  # fora da janela de envio
        body = {"command": "CONFIRM", "expected_version": v, "scheduled_at": _at(3).isoformat(), "location": "UBS", **bad}
        with pytest.raises(cs.CentralValidationError):
            cc.appointment_command(plan_id, item_id, _cmd(**body))
    with pytest.raises(cs.CentralValidationError):
        cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat()))
    r = cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat(), location="UBS"))
    with pytest.raises(cs.CentralConflict):  # já confirmada: usar remarcar
        cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=r["version"], scheduled_at=_at(3).isoformat(),
                                                      location="UBS"))
    with pytest.raises(cs.CentralConflict):  # versão do plano antiga
        cc.appointment_command(plan_id, item_id, _cmd(command="RESCHEDULE", expected_version=v, expected_revision=1,
                                                      scheduled_at=_at(4).isoformat(), location="UBS"))
    with pytest.raises(cs.CentralConflict):  # revisão da consulta antiga
        cc.appointment_command(plan_id, item_id, _cmd(command="CANCEL", expected_version=r["version"], expected_revision=7))
    other_plan, other_item, ov = _plan(care_type="VITALS")
    with pytest.raises(cs.CentralValidationError):
        cc.appointment_command(other_plan, other_item, _cmd(command="CONFIRM", expected_version=ov, scheduled_at=_at(3).isoformat(),
                                                            location="UBS"))


def test_territory_fail_closed(db):
    plan_id, item_id, v = _plan()
    with pytest.raises(cc.CentralNotFound):
        cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat(),
                                                      location="UBS", territories=[T_B]))
    d_plan, d_item, dv = _plan(patient="PAT-D", territories=[T_B])
    with pytest.raises(cc.CentralNotFound):  # item de outro plano
        cc.appointment_command(plan_id, d_item, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat(), location="UBS"))
    with pytest.raises(cs.CentralValidationError):
        cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat(),
                                                      location="UBS", territories=[]))
    assert _item_row(db, item_id)["event_state"] is None


def test_idempotent_replay_by_correlation_id(db):
    plan_id, item_id, v = _plan()
    body = _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat(), location="UBS", reminder_times=["09:00"])
    r1 = cc.appointment_command(plan_id, item_id, dict(body))
    r2 = cc.appointment_command(plan_id, item_id, dict(body))
    assert r2["replayed"] is True and r2["event_id"] == r1["event_id"] and r2["status"] == "CONFIRMED" and r2["event_revision"] == 1
    assert len(_schedules(db, item_id)) == 1
    p = _read(plan_id)
    assert len([e for e in p["events"] if e["action"] == "APPOINTMENT_CONFIRMED"]) == 1


# --------------------------------------------------------------------------- lembretes: remarcar sem duplicar, cancelar


def test_reschedule_cancels_old_reminders_and_creates_new_schedule_without_duplicates(db):
    plan_id, item_id, v = _plan()
    _enable_whatsapp(db)
    old_at = _at(3)
    r = cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=old_at.isoformat(),
                                                      location="UBS Centro", reminder_times=["09:00"]))
    day_before_9 = datetime.combine((old_at - timedelta(days=1)).date(), time(9, 0), tzinfo=BRT).astimezone(timezone.utc)
    msgs = _drain(db, day_before_9)  # apresentação (WELCOME) primeiro
    assert [m["message_kind"] for m in msgs] == ["WELCOME"]
    msgs = _drain(db, day_before_9)
    assert [m["message_kind"] for m in msgs] == ["CONFIRMED_EVENT"]
    assert "Consulta na UBS" in msgs[0]["message_text"] and f"{old_at:%d/%m/%Y} às 10:30, UBS Centro" in msgs[0]["message_text"]
    assert _drain(db, day_before_9) == []  # sem duplicar
    # Lembrete do dia da consulta já materializado (PENDING), depois remarcação.
    day_of_9 = datetime.combine(old_at.date(), time(9, 0), tzinfo=BRT).astimezone(timezone.utc)
    from app.services import whatsapp_care as care
    care.collect_due(now=day_of_9 - timedelta(minutes=10), claim=False, engine=db)
    with db.connect() as conn:
        pending = conn.execute(text("SELECT COUNT(*) FROM wa_care_dispatches WHERE status='PENDING'")).scalar()
    assert pending == 1
    new_at = _at(6, 14, 0)
    r2 = cc.appointment_command(plan_id, item_id, _cmd(command="RESCHEDULE", expected_version=r["version"], expected_revision=1,
                                                       scheduled_at=new_at.isoformat(), location="UBS Norte", reminder_times=["08:30"]))
    assert r2["status"] == "RESCHEDULED" and r2["event_revision"] == 2 and r2["blocked_reasons"] == []
    with db.connect() as conn:
        statuses = dict(conn.execute(text("SELECT status, COUNT(*) FROM wa_care_dispatches GROUP BY status")).fetchall())
    assert statuses.get("PENDING", 0) == 0 and statuses.get("CANCELLED") == 1
    scheds = _schedules(db, item_id)
    assert [s["status"] for s in scheds] == ["CANCELLED", "ACTIVE"]
    row = _item_row(db, item_id)
    assert row["event_state"] == "RESCHEDULED" and row["official_event_id"].startswith("central-apt-")
    # Na data antiga não sai nada; na nova sai uma única mensagem com a data nova.
    assert _drain(db, day_of_9) == []
    new_day_before = datetime.combine((new_at - timedelta(days=1)).date(), time(8, 30), tzinfo=BRT).astimezone(timezone.utc)
    msgs = _drain(db, new_day_before)
    assert len(msgs) == 1 and f"{new_at:%d/%m/%Y} às 14:00, UBS Norte" in msgs[0]["message_text"]
    assert _drain(db, new_day_before) == []
    # Depois do horário da consulta não sai lembrete.
    assert _drain(db, new_at.astimezone(timezone.utc) + timedelta(hours=1)) == []
    p = _read(plan_id)
    assert p["items"][0]["event_state"] == "RESCHEDULED" and p["items"][0]["event_location"] == "UBS Norte"
    assert "APPOINTMENT_RESCHEDULED" in [e["action"] for e in p["events"]]


def test_no_reminder_after_appointment_time(db):
    from app.services import whatsapp_care as care

    plan_id, item_id, v = _plan()
    _enable_whatsapp(db)
    at = _at(2, 9, 0)
    cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=at.isoformat(),
                                                  location="UBS", reminder_times=["08:00", "18:00"]))
    _drain(db, datetime.combine((at - timedelta(days=1)).date(), time(8, 0), tzinfo=BRT).astimezone(timezone.utc))  # WELCOME
    # 18:00 do dia da consulta (09:00): já passou, nada sai.
    assert _drain(db, datetime.combine(at.date(), time(18, 0), tzinfo=BRT).astimezone(timezone.utc)) == []
    plan = dict(_read(plan_id))
    with db.connect() as conn:
        p = dict(conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:i"), {"i": plan_id}).mappings().first())
        elig = care._target_eligibility(conn, p, "CARE_ITEM", item_id, at.astimezone(timezone.utc) + timedelta(minutes=1))
    assert not elig.ok and any("já ocorreu" in r for r in elig.reasons)
    assert plan["items"][0]["event_state"] == "CONFIRMED"


def test_cancel_cancels_reminders_without_completing_item(db):
    from app.services import whatsapp_care as care

    plan_id, item_id, v = _plan()
    _enable_whatsapp(db)
    at = _at(3)
    r = cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=at.isoformat(),
                                                      location="UBS", reminder_times=["09:00"]))
    day_before_9 = datetime.combine((at - timedelta(days=1)).date(), time(9, 0), tzinfo=BRT).astimezone(timezone.utc)
    care.collect_due(now=day_before_9, claim=False, engine=db)  # WELCOME pendente
    r2 = cc.appointment_command(plan_id, item_id, _cmd(command="CANCEL", expected_version=r["version"], expected_revision=1,
                                                       note="Paciente pediu cancelamento."))
    assert r2["status"] == "CANCELLED" and r2["event_revision"] == 2 and r2["blocked_reasons"] == []
    row = _item_row(db, item_id)
    assert row["status"] == "PENDING" and row["event_state"] == "CANCELLED" and row["event_confirmed_at"] is None
    assert [s["status"] for s in _schedules(db, item_id)] == ["CANCELLED"]
    with db.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM wa_care_dispatches WHERE status IN ('PENDING','CLAIMED')")).scalar() == 0
    assert _drain(db, day_before_9) == []
    with pytest.raises(cs.CentralValidationError):  # cancelar não aceita data
        cc.appointment_command(plan_id, item_id, _cmd(command="CANCEL", expected_version=r2["version"], expected_revision=2,
                                                      scheduled_at=_at(4).isoformat()))
    with pytest.raises(cs.CentralConflict):  # nada a cancelar/remarcar
        cc.appointment_command(plan_id, item_id, _cmd(command="RESCHEDULE", expected_version=r2["version"], expected_revision=2,
                                                      scheduled_at=_at(4).isoformat(), location="UBS"))
    # Nova confirmação depois do cancelamento: revisão continua subindo.
    r3 = cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=r2["version"], scheduled_at=_at(5).isoformat(),
                                                       location="UBS", reminder_times=["09:00"]))
    assert r3["status"] == "CONFIRMED" and r3["event_revision"] == 3
    assert [s["status"] for s in _schedules(db, item_id)] == ["CANCELLED", "ACTIVE"]
    actions = [e["action"] for e in _read(plan_id)["events"]]
    assert "APPOINTMENT_CANCELLED" in actions and actions.count("APPOINTMENT_CONFIRMED") == 2


def test_put_item_event_change_cancels_pending_reminders(db):
    """Travas extras no PUT do canal (008): mudar data/ID oficial cancela lembretes já gerados."""
    from app.services import whatsapp_care as care

    plan_id, item_id, v = _plan()
    _enable_whatsapp(db)
    at = _at(3)
    cc.appointment_command(plan_id, item_id, _cmd(command="CONFIRM", expected_version=v, scheduled_at=at.isoformat(),
                                                  location="UBS", reminder_times=["09:00"]))
    day_before_9 = datetime.combine((at - timedelta(days=1)).date(), time(9, 0), tzinfo=BRT).astimezone(timezone.utc)
    care.collect_due(now=day_before_9, claim=False, engine=db)
    row = _item_row(db, item_id)
    care.upsert_item(plan_id, item_id, {
        "care_type": "UBS_APPOINTMENT", "status": "PENDING", "patient_content": "Consulta na UBS", "content_approved_by": NURSE,
        "official_event_id": row["official_event_id"], "event_confirmed_at": row["event_confirmed_at"],
        "event_when_text": "outra data", "event_scheduled_at": (at + timedelta(days=1)).isoformat(),
    }, "test", engine=db)
    with db.connect() as conn:
        reasons = [r[0] for r in conn.execute(text("SELECT status_reason FROM wa_care_dispatches WHERE status='CANCELLED'"))]
    assert reasons  # o WELCOME pendente do item foi cancelado
    assert care.parse_ts(_item_row(db, item_id)["event_scheduled_at"]) == (at + timedelta(days=1)).astimezone(timezone.utc)


# --------------------------------------------------------------------------- HTTP


def test_http_route_scope_and_contract(db):
    plan_id, item_id, v = _plan()
    url = f"/api/v1/care-plans/{plan_id}/items/{item_id}/appointment"
    body = _cmd(command="CONFIRM", expected_version=v, scheduled_at=_at(3).isoformat(), location="UBS", reminder_times=["09:00"])
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, json=body, headers=READ).status_code == 403
    r = client.post(url, json=body, headers=WRITE)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["status"] == "CONFIRMED" and res["care_plan_item_id"] == item_id and res["event_revision"] == 1
    assert client.post(url, json=dict(body, correlation_id=corr()), headers=WRITE).status_code == 409
    assert client.post(url, json=dict(body, correlation_id=corr(), territories=[T_B]), headers=WRITE).status_code == 404
    assert client.post(url, json=dict(body, correlation_id=corr(), command="NOPE"), headers=WRITE).status_code == 422
    paths = client.get("/openapi.json").json()["paths"]
    assert "post" in paths["/api/v1/care-plans/{care_plan_id}/items/{care_plan_item_id}/appointment"]
