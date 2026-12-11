"""Central Operacional no Core (010): alertas, planos (008) e transições — dados sintéticos."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.api_server import app
from src.ops import central_store as cs
from src.ops import operational_patients as op
from src.ops.operational_patients import OperationalDbUnavailable, TerritoryScope

client = TestClient(app)
READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
INGEST = {"X-API-Key": "ht_ingest_test_key_32chars_long_token"}

_ENROLLMENTS = """CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, programs TEXT,
 diseases TEXT, is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, created_at TEXT, updated_at TEXT)"""
_PLANS = """CREATE TABLE wa_care_plans (care_plan_id TEXT PRIMARY KEY, patient_ref TEXT NOT NULL, patient_id_enc TEXT NOT NULL,
 origin TEXT NOT NULL, status TEXT NOT NULL, hospitalization_id TEXT, transition_id TEXT, plan_version INTEGER NOT NULL DEFAULT 1,
 responsible_professional_id TEXT NOT NULL, timezone TEXT, created_by TEXT NOT NULL, created_at TEXT, updated_at TEXT)"""
_ITEMS = """CREATE TABLE wa_care_plan_items (care_plan_item_id TEXT PRIMARY KEY, care_plan_id TEXT NOT NULL, care_type TEXT NOT NULL,
 catalog_ref TEXT, status TEXT NOT NULL, patient_content_enc TEXT, content_version INTEGER DEFAULT 1, content_approved_by TEXT,
 content_approved_at TEXT, official_event_id TEXT, event_confirmed_at TEXT, event_when_enc TEXT, updated_at TEXT)"""
T_A1 = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-1"}
T_A2 = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-2"}
T_B = {"municipality_id": "mun-b", "ubs_id": "ubs-9", "microarea_id": "ma-1"}


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'central.db'}")
    cs.apply_schema(engine)
    cs.apply_schema(engine)  # idempotente
    with engine.begin() as conn:
        for ddl in (_ENROLLMENTS, _PLANS, _ITEMS):
            conn.execute(text(ddl))
        for pid, t in (("PAT-A", T_A1), ("PAT-B", T_A2), ("PAT-D", T_B)):
            conn.execute(text("INSERT INTO enrollments (patient_id, display_name, phone, programs, diseases, is_demo, municipality_id, ubs_id, microarea_id) "
                              "VALUES (:p, :n, '5500000000000', '[\"has\"]', '[\"dm\"]', 1, :m, :u, :a)"),
                         {"p": pid, "n": f"Sintético {pid}", "m": t["municipality_id"], "u": t["ubs_id"], "a": t["microarea_id"]})
        for cid, pid, status in (("CP-1", "PAT-A", "ACTIVE"), ("CP-2", "PAT-D", "DRAFT"), ("CP-3", "PAT-X", "ACTIVE")):
            conn.execute(text("INSERT INTO wa_care_plans (care_plan_id, patient_ref, patient_id_enc, origin, status, plan_version, "
                              "responsible_professional_id, created_by, created_at, updated_at) VALUES (:c, :p, 'enc', 'PERSONALIZED', :s, 2, "
                              "'prof-1', 'prof-1', '2026-12-01T10:00:00+00:00', '2026-12-02T10:00:00+00:00')"), {"c": cid, "p": pid, "s": status})
        conn.execute(text("INSERT INTO wa_care_plan_items (care_plan_item_id, care_plan_id, care_type, status, patient_content_enc, updated_at) "
                          "VALUES ('CP-1:a', 'CP-1', 'VITALS', 'PENDING', 'enc1:segredo', '2026-12-02T10:00:00+00:00'), "
                          "('CP-1:b', 'CP-1', 'ACS_VISIT', 'COMPLETED', NULL, '2026-12-02T10:00:00+00:00')"))
    op.set_engine(engine)
    try:
        yield engine
    finally:
        op.reset_engine()


def _alert(**kw):
    base = {"patient_id": "PAT-A", **T_A1, "alert_level": 3, "alert_type": "n2u_003", "display_name": "Crise sintética",
            "occurred_at": "2026-12-10T12:00:00+00:00"}
    base.update(kw)
    return base


def test_record_alert_is_traceable_idempotent_and_validated(db):
    first = cs.record_alert(_alert(source_ref="reading-1"), actor="motor", source="ALERT_MATRIX")
    again = cs.record_alert(_alert(source_ref="reading-1"), actor="motor", source="ALERT_MATRIX")
    assert first["created"] and not again["created"] and again["alert_id"] == first["alert_id"]
    items, total = cs.list_alerts([TerritoryScope("mun-a")])
    assert total == 1
    a = items[0]
    assert a["nurse_conduct_deadline_at"].startswith("2026-12-10T14:00")  # SLA de 2 h da decisão
    assert a["source"] == "ALERT_MATRIX" and a["demo_seed"] is False
    assert [e["action"] for e in a["events"]] == ["ALERT_RECORDED"]
    assert a["patient"]["display_name"] == "Sintético PAT-A" and "phone" not in a["patient"]
    for bad in ({"alert_level": 4}, {"status": "DONE"}, {"microarea_id": ""}, {"occurred_at": "ontem"}):
        with pytest.raises(cs.CentralValidationError):
            cs.record_alert(_alert(**bad), actor="motor", source="ALERT_MATRIX")
    with pytest.raises(cs.CentralValidationError):
        cs.record_alert(_alert(), actor="motor", source="INVENTADO")


def test_alert_from_matrix_uses_engine_catalog():
    payload = cs.alert_from_matrix("PAT-A", T_A1, {"primary_rule_id": "n2u_003", "max_severity": "critico"},
                                   occurred_at="2026-12-10T12:00:00+00:00", reading_ref="r-9")
    assert payload["alert_level"] == 3 and payload["alert_type"] == "n2u_003"
    assert payload["display_name"] == "Possível crise hipertensiva associada a taquicardia"
    assert cs.alert_from_matrix("PAT-A", T_A1, {"max_severity": "none"}, occurred_at="2026-12-10T12:00:00Z") is None


def test_alerts_endpoint_scope_and_fail_closed(db):
    cs.record_alert(_alert(), actor="seed", source="DEMO_SEED", seed_tag="DEMO-SEED")
    cs.record_alert(_alert(patient_id="PAT-B", microarea_id="ma-2", status="CLOSED"), actor="seed", source="DEMO_SEED")
    cs.record_alert(_alert(patient_id="PAT-D", **T_B), actor="seed", source="DEMO_SEED")
    assert client.get("/api/v1/alerts?municipality_id=mun-a").status_code == 401
    assert client.get("/api/v1/alerts?municipality_id=mun-a", headers=INGEST).status_code == 403
    assert client.get("/api/v1/alerts", headers=READ).status_code == 422
    assert client.get("/api/v1/alerts?ubs_id=ubs-1", headers=READ).status_code == 400
    assert client.get("/api/v1/alerts?municipality_id=mun-a&status=X", headers=READ).status_code == 400
    micro = client.get("/api/v1/alerts?municipality_id=mun-a&ubs_id=ubs-1&microarea_id=ma-1", headers=READ).json()
    assert micro["total"] == 1 and micro["items"][0]["patient_id"] == "PAT-A" and micro["items"][0]["demo_seed"] is True
    closed = client.get("/api/v1/alerts?municipality_id=mun-a&status=CLOSED", headers=READ).json()
    assert closed["total"] == 1 and closed["items"][0]["closed_at"] is not None
    assert [e["action"] for e in closed["items"][0]["events"]] == ["ALERT_RECORDED", "ALERT_CLOSED"]
    assert client.get("/api/v1/alerts?municipality_id=mun-a&limit=1&offset=1", headers=READ).json()["total"] == 2
    assert cs.list_alerts([]) == ([], 0)


def test_care_plans_read_existing_whatsapp_plans_by_enrollment_territory(db):
    cs.record_care_plan_event("CP-1", "PLAN_RECORDED", actor="seed", source="DEMO_SEED", seed_tag="DEMO-SEED")
    res = client.get("/api/v1/care-plans?municipality_id=mun-a", headers=READ)
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1  # CP-3 sem cadastro e CP-2 de outro município não aparecem
    plan = body["items"][0]
    assert plan["care_plan_id"] == "CP-1" and plan["microarea_id"] == "ma-1" and plan["version"] == 2
    assert [(i["care_type"], i["status"]) for i in plan["items"]] == [("VITALS", "PENDING"), ("ACS_VISIT", "COMPLETED")]
    assert "segredo" not in res.text and "patient_content" not in res.text
    assert plan["events"][0]["action"] == "PLAN_RECORDED"
    assert client.get("/api/v1/care-plans?municipality_id=mun-b", headers=READ).json()["items"][0]["care_plan_id"] == "CP-2"
    assert client.get("/api/v1/care-plans?municipality_id=mun-a&care_plan_id=CP-2", headers=READ).json()["total"] == 0
    assert client.get("/api/v1/care-plans?municipality_id=mun-z", headers=READ).json() == {"items": [], "total": 0, "limit": 50, "offset": 0}


def test_without_database_returns_503_without_leaking():
    op.reset_engine()
    for path in ("alerts", "care-plans", "care-transitions"):
        res = client.get(f"/api/v1/{path}?municipality_id=mun-a", headers=READ)
        assert res.status_code == 503
        assert "postgres" not in res.text.lower() and "DATABASE" not in res.text


def test_postgres_migration_requires_confirmation():
    class Fake:
        class dialect:
            name = "postgresql"
    with pytest.raises(OperationalDbUnavailable):
        cs.apply_schema(Fake())


_ACS_HOSP = """CREATE TABLE acs_hospitalizations (hospitalization_id TEXT PRIMARY KEY, patient_id TEXT NOT NULL, municipality_id TEXT NOT NULL,
 ubs_id TEXT NOT NULL, microarea_id TEXT NOT NULL, status TEXT NOT NULL, admitted_at TEXT NOT NULL, discharged_at TEXT,
 admission TEXT NOT NULL, discharge TEXT, version INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, discharged_by TEXT,
 created_at TEXT, updated_at TEXT)"""


def _acs_hosp(conn, hid, pid, t, status, admitted, discharged):
    conn.execute(text("INSERT INTO acs_hospitalizations VALUES (:h, :p, :m, :u, :a, :s, :adm, :dis, 'enc1:x', NULL, 1, 'actor', NULL, :adm, :upd)"),
                 {"h": hid, "p": pid, "m": t["municipality_id"], "u": t["ubs_id"], "a": t["microarea_id"], "s": status,
                  "adm": admitted, "dis": discharged, "upd": discharged or admitted})


def test_transitions_read_acs_hospitalizations_011_without_own_episode_table(db):
    assert cs.list_transitions([TerritoryScope(**T_A1)]) == ([], 0)  # sem 011: nada (não duplica internação)
    with db.begin() as conn:
        assert not cs._table_exists(conn, "ops_hospitalizations")
        conn.execute(text(_ACS_HOSP))
        _acs_hosp(conn, "ACS-H0", "PAT-A", T_A1, "DISCHARGED", "2026-11-10T10:00:00+00:00", "2026-11-20T10:00:00+00:00")
        _acs_hosp(conn, "ACS-H1", "PAT-A", T_A1, "DISCHARGED", "2026-12-01T10:00:00+00:00", "2026-12-05T10:00:00+00:00")
        _acs_hosp(conn, "ACS-H2", "PAT-B", T_A2, "HOSPITALIZED", "2026-12-09T10:00:00+00:00", None)
        _acs_hosp(conn, "ACS-H3", "PAT-D", T_B, "DISCHARGED", "2026-12-01T10:00:00+00:00", "2026-12-02T10:00:00+00:00")
        conn.execute(text("UPDATE wa_care_plans SET hospitalization_id = 'ACS-H1' WHERE care_plan_id = 'CP-1'"))
    items, total = cs.list_transitions([TerritoryScope(**T_A1)])
    assert total == 2  # ACS-H2 é de outra microárea e ACS-H3 de outro município
    h = {i["hospitalization_id"]: i for i in items}["ACS-H1"]
    assert h["source"] == "ACS_APP" and h["status"] == "DISCHARGED" and "admission" not in h and "discharge" not in h
    assert h["readmission_flag"] is True and h["previous_hospitalization_id"] == "ACS-H0"
    t = h["transition"]
    assert t["transition_id"] == "ACS-H1:transicao" and t["status"] == "ACTIVE_POST_DISCHARGE" and t["care_plan_id"] == "CP-1"
    assert t["first_contact_deadline_at"].startswith("2026-12-07T10:00:00") and t["destination_health_unit_id"] == "ubs-1"
    assert [e["action"] for e in h["events"]] == ["ADMISSION_RECORDED", "DISCHARGE_RECORDED"]
    assert "phone" not in (h["patient"] or {})
    # estado gravado da transição (1º contato + conclusão) com trilha
    with pytest.raises(cs.CentralConflict):
        cs.record_transition("ACS-H2", {}, actor="seed", source="DEMO_SEED")
    with pytest.raises(cs.CentralValidationError):
        cs.record_transition("NOPE", {}, actor="seed", source="DEMO_SEED")
    cs.record_transition("ACS-H1", {"status": "ACTIVE_POST_DISCHARGE", "care_plan_id": "CP-1", "first_contact_at": "2026-12-06T09:00:00+00:00",
                                    "risk_level_at_discharge": "HIGH", "risk_score_at_discharge": 62}, actor="seed", source="DEMO_SEED", seed_tag="DEMO-SEED")
    cs.record_transition("ACS-H1", {"status": "COMPLETED", "care_plan_id": "CP-1", "first_contact_at": "2026-12-06T09:00:00+00:00",
                                    "completed_at": "2026-12-09T09:00:00+00:00"}, actor="seed", source="DEMO_SEED", seed_tag="DEMO-SEED")
    res = client.get("/api/v1/care-transitions?municipality_id=mun-a&ubs_id=ubs-1&microarea_id=ma-1&hospitalization_id=ACS-H1", headers=READ)
    assert res.status_code == 200 and res.json()["total"] == 1
    h = res.json()["items"][0]
    assert h["demo_seed"] is True and h["transition"]["status"] == "COMPLETED" and h["transition"]["version"] == 2
    assert [e["action"] for e in h["events"]] == ["ADMISSION_RECORDED", "DISCHARGE_RECORDED", "TRANSITION_OPENED",
                                                  "FIRST_CONTACT_RECORDED", "TRANSITION_COMPLETED"]
    assert client.get("/api/v1/care-transitions?municipality_id=mun-b", headers=READ).json()["total"] == 1
    assert client.get("/api/v1/care-transitions", headers=READ).status_code == 422
