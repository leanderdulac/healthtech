"""Central Operacional — ações de escrita da Web (014): alertas, planos de cuidado e transições. Só dados sintéticos."""

from __future__ import annotations

import logging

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
T_A2 = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-2"}
T_B = {"municipality_id": "mun-b", "ubs_id": "ubs-9", "microarea_id": "ma-1"}
ACTOR = "web:prof-sint-1"

_ENROLLMENTS = """CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, programs TEXT,
 diseases TEXT, is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, created_at TEXT, updated_at TEXT)"""
_ACS_HOSP = """CREATE TABLE acs_hospitalizations (hospitalization_id TEXT PRIMARY KEY, patient_id TEXT NOT NULL, municipality_id TEXT NOT NULL,
 ubs_id TEXT NOT NULL, microarea_id TEXT NOT NULL, status TEXT NOT NULL, admitted_at TEXT NOT NULL, discharged_at TEXT,
 admission TEXT NOT NULL, discharge TEXT, version INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, discharged_by TEXT,
 created_at TEXT, updated_at TEXT)"""


@pytest.fixture
def db(tmp_path):
    from app.services import whatsapp_care as care

    engine = create_engine(f"sqlite:///{tmp_path / 'escrita.db'}")
    cs.apply_schema(engine)
    care.apply_schema(engine)
    with engine.begin() as conn:
        conn.execute(text(_ENROLLMENTS))
        conn.execute(text(_ACS_HOSP))
        for pid, t in (("PAT-A", T_A1), ("PAT-B", T_A2), ("PAT-D", T_B)):
            conn.execute(text("INSERT INTO enrollments (patient_id, display_name, programs, is_demo, municipality_id, ubs_id, microarea_id) "
                              "VALUES (:p, :n, '[]', 1, :m, :u, :a)"),
                         {"p": pid, "n": f"Sintético {pid}", "m": t["municipality_id"], "u": t["ubs_id"], "a": t["microarea_id"]})
        for hid, pid, t, st, dis in (("H-A", "PAT-A", T_A1, "DISCHARGED", "2026-12-05T10:00:00+00:00"),
                                     ("H-B", "PAT-B", T_A2, "HOSPITALIZED", None),
                                     ("H-D", "PAT-D", T_B, "DISCHARGED", "2026-12-05T10:00:00+00:00")):
            conn.execute(text("INSERT INTO acs_hospitalizations VALUES (:h, :p, :m, :u, :a, :s, '2026-12-01T10:00:00+00:00', :d, 'enc1:x', "
                              "NULL, 1, 'acs', NULL, '2026-12-01T10:00:00+00:00', '2026-12-05T10:00:00+00:00')"),
                         {"h": hid, "p": pid, "m": t["municipality_id"], "u": t["ubs_id"], "a": t["microarea_id"], "s": st, "d": dis})
    op.set_engine(engine)
    for pid, t, ref in (("PAT-A", T_A1, "r-a"), ("PAT-B", T_A2, "r-b"), ("PAT-D", T_B, "r-d")):
        cs.record_alert({"alert_id": f"ALT-{pid}", "patient_id": pid, **t, "alert_level": 3, "alert_type": "n2u_003",
                         "occurred_at": "2026-12-10T12:00:00+00:00", "source_ref": ref}, actor="core:alert_matrix", source="ALERT_MATRIX")
    try:
        yield engine
    finally:
        op.reset_engine()


def _cmd(**kw):
    base = {"actor_ref": ACTOR, "territories": [T_A1], "correlation_id": kw.pop("corr", None) or f"corr-{id(kw)}-{len(kw)}"}
    base.update(kw)
    return base


_N = iter(range(10_000))


def corr() -> str:
    return f"corr-sint-{next(_N)}"


def _alert(alert_id="ALT-PAT-A", scope=None):
    items, _ = cs.list_alerts([TerritoryScope(**(scope or T_A1))], alert_id=alert_id)
    return items[0] if items else None


# --------------------------------------------------------------------------- alertas


def test_alert_full_cycle_with_audit_trail_and_encrypted_note_slot(db):
    r = cc.alert_command("ALT-PAT-A", _cmd(command="ACKNOWLEDGE", correlation_id=corr(), expected_version=1))
    assert r["status"] == "IN_REVIEW" and r["version"] == 2 and not r["replayed"]
    cc.alert_command("ALT-PAT-A", _cmd(command="ADD_NOTE", correlation_id=corr(), note="Contato telefônico sintético feito."))
    cc.alert_command("ALT-PAT-A", _cmd(command="REFER", correlation_id=corr(), reason_code="REFER_RT"))
    a = _alert()
    assert a["status"] == "AWAITING_RT" and a["responsible_role"] == "OPERATIONS_RT"
    cc.alert_command("ALT-PAT-A", _cmd(command="RESOLVE", correlation_id=corr(), reason_code="RESOLVED_CONTACT",
                                      override_reason="ALREADY_EVALUATED_STABLE", actor_role="NURSE"))
    a = _alert()
    assert a["status"] == "CLOSED" and a["closed_at"]
    cc.alert_command("ALT-PAT-A", _cmd(command="REOPEN", correlation_id=corr(), note="Paciente voltou a apresentar sintoma (sintético)."))
    a = _alert()
    assert a["status"] == "IN_REVIEW" and a["closed_at"] is None and a["version"] == 6
    actions = [e["action"] for e in a["events"]]
    assert actions == ["ALERT_RECORDED", "ALERT_ACKNOWLEDGED", "ALERT_NOTE_ADDED", "ALERT_REFERRED", "ALERT_CLOSED", "ALERT_REOPENED"]
    web = [e for e in a["events"] if e["source"] == "WEB"]
    assert all(e["actor_professional_id"] == "prof-sint-1" for e in web)
    assert web[1]["note"] == "Contato telefônico sintético feito." and web[2]["reason_code"] == "REFER_RT"
    with db.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM ops_record_details WHERE entity_id='ALT-PAT-A'")).scalar_one()
    assert n == 5


def test_alert_outside_territory_is_not_found_and_untouched(db):
    with pytest.raises(cc.CentralNotFound):
        cc.alert_command("ALT-PAT-D", _cmd(command="RESOLVE", correlation_id=corr(), reason_code="RESOLVED_OTHER",
                                           override_reason="OTHER", actor_role="NURSE", note="Fora do território (sintético)."))
    with pytest.raises(cc.CentralNotFound):  # mesma UBS, outra microárea
        cc.alert_command("ALT-PAT-B", _cmd(command="ACKNOWLEDGE", correlation_id=corr()))
    with pytest.raises(cc.CentralNotFound):
        cc.alert_command("ALT-INEXISTENTE", _cmd(command="ACKNOWLEDGE", correlation_id=corr()))
    d = _alert("ALT-PAT-D", T_B)
    assert d["status"] == "NEW" and d["version"] == 1 and [e["action"] for e in d["events"]] == ["ALERT_RECORDED"]
    # escopo municipal cobre todas as UBS do município
    r = cc.alert_command("ALT-PAT-B", _cmd(command="ACKNOWLEDGE", correlation_id=corr(), territories=[{"municipality_id": "mun-a"}]))
    assert r["status"] == "IN_REVIEW"


def test_alert_validation_conflicts_and_idempotency(db):
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="ADD_NOTE", correlation_id=corr()))  # nota obrigatória
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="REFER", correlation_id=corr(), reason_code="INVENTADO"))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="ACKNOWLEDGE", correlation_id=corr(), territories=[]))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="ACKNOWLEDGE", correlation_id=corr(), actor_ref="prof-sem-prefixo"))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="ADD_NOTE", correlation_id=corr(), note="x" * 1001))
    with pytest.raises(cs.CentralConflict):
        cc.alert_command("ALT-PAT-A", _cmd(command="ACKNOWLEDGE", correlation_id=corr(), expected_version=7))
    with pytest.raises(cs.CentralConflict):
        cc.alert_command("ALT-PAT-A", _cmd(command="REOPEN", correlation_id=corr()))
    c = corr()
    first = cc.alert_command("ALT-PAT-A", _cmd(command="RESOLVE", correlation_id=c, reason_code="RESOLVED_VISIT",
                                               override_reason="CONDUCT_ADJUSTED", actor_role="NURSE"))
    again = cc.alert_command("ALT-PAT-A", _cmd(command="RESOLVE", correlation_id=c, reason_code="RESOLVED_VISIT",
                                               override_reason="CONDUCT_ADJUSTED", actor_role="NURSE"))
    assert again["replayed"] and again["event_id"] == first["event_id"] and again["version"] == first["version"]
    with pytest.raises(cs.CentralConflict):
        cc.alert_command("ALT-PAT-A", _cmd(command="RESOLVE", correlation_id=corr(), reason_code="RESOLVED_VISIT",
                                           override_reason="CONDUCT_ADJUSTED", actor_role="NURSE"))
    with pytest.raises(cs.CentralConflict):  # correlação reaproveitada em outro alerta
        cc.alert_command("ALT-PAT-B", _cmd(command="ACKNOWLEDGE", correlation_id=c, territories=[T_A2]))


def test_reopen_matrix_alert_blocked_when_same_rule_already_open(db):
    cc.alert_command("ALT-PAT-A", _cmd(command="RESOLVE", correlation_id=corr(), reason_code="RESOLVED_OTHER",
                                      override_reason="OTHER", actor_role="PHYSICIAN", note="Encerrado após revisão sintética."))
    cs.record_alert({"alert_id": "ALT-PAT-A-2", "patient_id": "PAT-A", **T_A1, "alert_level": 2, "alert_type": "n2u_003",
                     "occurred_at": "2026-12-11T12:00:00+00:00", "source_ref": "r-a-2"}, actor="core:alert_matrix", source="ALERT_MATRIX")
    with pytest.raises(cs.CentralConflict):
        cc.alert_command("ALT-PAT-A", _cmd(command="REOPEN", correlation_id=corr()))


def test_note_never_reaches_logs(db, caplog):
    caplog.set_level(logging.DEBUG)
    secret = "NOTA-SINTETICA-QUE-NAO-PODE-IR-PARA-LOG"
    cc.alert_command("ALT-PAT-A", _cmd(command="ADD_NOTE", correlation_id=corr(), note=secret))
    with pytest.raises(cs.CentralConflict):
        cc.alert_command("ALT-PAT-A", _cmd(command="REOPEN", correlation_id=corr(), note=secret))
    assert secret not in caplog.text


def test_note_requires_field_crypto_outside_sqlite():
    class _Dialect:
        name = "postgresql"

    class _Engine:
        dialect = _Dialect()

    class _Conn:
        engine = _Engine()

    with pytest.raises(op.OperationalDbUnavailable):
        cc._seal_note(_Conn(), "nota", "evt_1")
    assert cc._seal_note(_Conn(), None, "evt_1") is None


# --------------------------------------------------------------------------- transições


def test_transition_follow_up_first_contact_and_status_cycle(db):
    r = cc.transition_command("H-A", _cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="CONTACT_PHONE",
                                          note="Ligação sintética pós-alta; sem queixas.", contact_at="2026-12-06T10:00:00+00:00"))
    assert r["transition_id"] == "H-A:transicao" and r["version"] == 2
    cc.transition_command("H-A", _cmd(command="UPDATE_STATUS", correlation_id=corr(), status="ACTIVE_POST_DISCHARGE",
                                      counterreferral_status="AVAILABLE_TO_UNIT", expected_version=2))
    done = cc.transition_command("H-A", _cmd(command="UPDATE_STATUS", correlation_id=corr(), status="COMPLETED", note="Alta do acompanhamento."))
    assert done["status"] == "COMPLETED"
    items, _ = cs.list_transitions([TerritoryScope(**T_A1)], hospitalization_id="H-A")
    t = items[0]["transition"]
    assert t["status"] == "COMPLETED" and t["first_contact_at"].startswith("2026-12-06T10:00") and t["completed_at"]
    assert t["counterreferral_status"] == "AVAILABLE_TO_UNIT"
    actions = [e["action"] for e in items[0]["events"]]
    for expected in ("TRANSITION_OPENED", "TRANSITION_FOLLOW_UP_RECORDED", "FIRST_CONTACT_RECORDED", "TRANSITION_UPDATED",
                     "TRANSITION_STATUS_CHANGED", "COUNTERREFERRAL_AVAILABLE", "TRANSITION_COMPLETED"):
        assert expected in actions
    follow = next(e for e in items[0]["events"] if e["action"] == "TRANSITION_FOLLOW_UP_RECORDED")
    assert follow["note"].startswith("Ligação sintética") and follow["reason_code"] == "CONTACT_PHONE"
    with pytest.raises(cs.CentralConflict):
        cc.transition_command("H-A", _cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="CLINICAL_UPDATE", note="depois"))


def test_transition_scope_discharge_and_validation(db):
    with pytest.raises(cc.CentralNotFound):
        cc.transition_command("H-D", _cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="CONTACT_PHONE", note="x"))
    with pytest.raises(cc.CentralNotFound):
        cc.transition_command("H-B", _cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="CONTACT_PHONE", note="x"))
    with pytest.raises(cs.CentralConflict):  # no território, mas ainda internado
        cc.transition_command("H-B", _cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="CONTACT_PHONE", note="x", territories=[T_A2]))
    with pytest.raises(cs.CentralValidationError):
        cc.transition_command("H-A", _cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="CONTACT_PHONE"))
    with pytest.raises(cs.CentralValidationError):
        cc.transition_command("H-A", _cmd(command="UPDATE_STATUS", correlation_id=corr()))
    with pytest.raises(cs.CentralValidationError):  # contato antes da alta
        cc.transition_command("H-A", _cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="CONTACT_UBS", note="x",
                                          contact_at="2026-11-01T10:00:00+00:00"))
    with pytest.raises(cs.CentralValidationError):  # plano de outro paciente
        cc.transition_command("H-A", _cmd(command="UPDATE_STATUS", correlation_id=corr(), care_plan_id="cp-inexistente"))
    with db.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM ops_care_transitions")).scalar_one() == 0


# --------------------------------------------------------------------------- planos


def test_create_and_edit_care_plan_with_items_medications_goals(db):
    r = cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-A", origin="HOSPITAL_DISCHARGE", hospitalization_id="H-A",
                                 status="DRAFT", goals="Meta sintética: PA < 140/90 em 30 dias.",
                                 items=[{"care_type": "VITALS"}, {"care_type": "ACS_VISIT", "status": "PENDING"}],
                                 medications=[{"official_orientation_ref": "RX-SINT-1"}]))
    pid = r["care_plan_id"]
    assert r["status"] == "DRAFT" and r["version"] == 1
    items, _ = cs.list_care_plans([TerritoryScope(**T_A1)], care_plan_id=pid)
    p = items[0]
    assert p["origin"] == "HOSPITAL_DISCHARGE" and p["responsible_professional_id"] == "prof-sint-1" and p["created_by"] == ACTOR
    assert sorted(i["care_type"] for i in p["items"]) == ["ACS_VISIT", "VITALS"]
    assert p["medications"][0]["official_orientation_ref"] == "RX-SINT-1" and "instruction_enc" not in p["medications"][0]
    assert p["events"][0]["note"].startswith("Meta sintética") and p["events"][0]["reason_code"] == "GOALS"
    vitals = next(i for i in p["items"] if i["care_type"] == "VITALS")
    med = p["medications"][0]
    up = cc.update_care_plan(pid, _cmd(correlation_id=corr(), expected_version=1, status="ACTIVE",
                                       items=[{"care_plan_item_id": vitals["care_plan_item_id"], "care_type": "VITALS", "status": "COMPLETED"},
                                              {"care_type": "UBS_APPOINTMENT"}],
                                       medications=[{"medication_entry_id": med["medication_entry_id"], "official_orientation_ref": "RX-SINT-1",
                                                     "status": "SUSPENDED"}]))
    assert up["status"] == "ACTIVE" and up["version"] == 2
    cc.update_care_plan(pid, _cmd(correlation_id=corr(), expected_version=2, goals="Meta revisada (sintética)."))
    items, _ = cs.list_care_plans([TerritoryScope(**T_A1)], care_plan_id=pid)
    p = items[0]
    assert p["status"] == "ACTIVE" and p["version"] == 3 and len(p["items"]) == 3
    assert p["medications"][0]["status"] == "SUSPENDED"
    actions = [e["action"] for e in p["events"]]
    for expected in ("PLAN_RECORDED", "PLAN_ITEMS_UPDATED", "PLAN_MEDICATIONS_UPDATED", "PLAN_UPDATED", "PLAN_ACTIVATED", "PLAN_GOALS_UPDATED"):
        assert expected in actions
    with pytest.raises(cs.CentralConflict):  # versão antiga
        cc.update_care_plan(pid, _cmd(correlation_id=corr(), expected_version=1, status="COMPLETED"))


def test_care_plan_territory_and_validation(db):
    with pytest.raises(cc.CentralNotFound):
        cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-D"))
    with pytest.raises(cc.CentralNotFound):
        cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-B"))
    with pytest.raises(cs.CentralValidationError):
        cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-A", origin="HOSPITAL_DISCHARGE"))
    with pytest.raises(cs.CentralValidationError):
        cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-A", hospitalization_id="H-D"))  # episódio de outro paciente
    with pytest.raises(cs.CentralValidationError):
        cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-A", items=[{"care_type": "INVENTADO"}]))
    with pytest.raises(cs.CentralValidationError):
        cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-A", status="COMPLETED"))
    other = cc.create_care_plan(_cmd(correlation_id=corr(), patient_id="PAT-D", territories=[T_B]))
    with pytest.raises(cc.CentralNotFound):  # editar plano de fora do território
        cc.update_care_plan(other["care_plan_id"], _cmd(correlation_id=corr(), expected_version=1, status="ACTIVE"))
    with pytest.raises(cs.CentralValidationError):
        cc.update_care_plan(other["care_plan_id"], _cmd(correlation_id=corr(), territories=[T_B]))  # sem expected_version
    c = corr()
    a = cc.create_care_plan(_cmd(correlation_id=c, patient_id="PAT-A"))
    b = cc.create_care_plan(_cmd(correlation_id=c, patient_id="PAT-A"))
    assert b["replayed"] and b["care_plan_id"] == a["care_plan_id"]


# --------------------------------------------------------------------------- HTTP


def test_http_routes_require_write_scope_and_map_errors(db):
    body = _cmd(command="ACKNOWLEDGE", correlation_id=corr())
    assert client.post("/api/v1/alerts/ALT-PAT-A/commands", json=body).status_code in (401, 403)
    assert client.post("/api/v1/alerts/ALT-PAT-A/commands", json=body, headers=READ).status_code == 403
    ok = client.post("/api/v1/alerts/ALT-PAT-A/commands", json=body, headers=WRITE)
    assert ok.status_code == 200 and ok.json()["result"]["status"] == "IN_REVIEW"
    out = client.post("/api/v1/alerts/ALT-PAT-D/commands", json=_cmd(command="ACKNOWLEDGE", correlation_id=corr()), headers=WRITE)
    assert out.status_code == 404 and "PAT-D" not in out.text
    assert client.post("/api/v1/alerts/ALT-PAT-A/commands", json=_cmd(command="XYZ", correlation_id=corr()), headers=WRITE).status_code == 422
    assert client.post("/api/v1/alerts/ALT-PAT-A/commands", json=_cmd(command="ACKNOWLEDGE", correlation_id=corr(), expected_version=99),
                       headers=WRITE).status_code == 409
    created = client.post("/api/v1/care-plans", json=_cmd(correlation_id=corr(), patient_id="PAT-A", items=[{"care_type": "GUIDANCE"}]), headers=WRITE)
    assert created.status_code == 201
    cid = created.json()["result"]["care_plan_id"]
    edit = client.post(f"/api/v1/care-plans/{cid}/commands", json=_cmd(correlation_id=corr(), expected_version=1, status="ACTIVE"), headers=WRITE)
    assert edit.status_code == 200 and edit.json()["result"]["status"] == "ACTIVE"
    tr = client.post("/api/v1/care-transitions/H-A/commands",
                     json=_cmd(command="FOLLOW_UP", correlation_id=corr(), reason_code="NO_CONTACT", note="Sem resposta (sintético)."), headers=WRITE)
    assert tr.status_code == 200
    assert client.post("/api/v1/care-plans", json=[1, 2], headers=WRITE).status_code == 422
    # leitura continua exigindo território e devolve as notas só no item autorizado
    got = client.get("/api/v1/alerts?municipality_id=mun-a&ubs_id=ubs-1&microarea_id=ma-1", headers=READ).json()
    assert [i["status"] for i in got["items"]] == ["IN_REVIEW"]


def test_http_unavailable_without_014(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'sem014.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE ops_alerts (alert_id TEXT PRIMARY KEY)"))
    op.set_engine(engine)
    try:
        r = client.post("/api/v1/alerts/X/commands", json=_cmd(command="ACKNOWLEDGE", correlation_id=corr()), headers=WRITE)
        assert r.status_code == 503 and "sqlite" not in r.text.lower()
    finally:
        op.reset_engine()
