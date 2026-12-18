"""Override humano obrigatório na Central: motivo estruturado + trilha 016. Só dados sintéticos."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.api_server import app
from src.ops import central_commands as cc
from src.ops import central_store as cs
from src.ops import operational_patients as op
from src.ops.operational_patients import TerritoryScope

client = TestClient(app)
WRITE = {"X-API-Key": "ht_care_write_test_key_32chars_token"}

T_A1 = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-1"}
T_B = {"municipality_id": "mun-b", "ubs_id": "ubs-9", "microarea_id": "ma-1"}
ACTOR = "web:prof-sint-1"

_ENROLLMENTS = """CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, programs TEXT,
 diseases TEXT, is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, created_at TEXT, updated_at TEXT)"""

_N = iter(range(10_000))


def corr() -> str:
    return f"corr-ovr-{next(_N)}"


def _cmd(**kw):
    base = {"actor_ref": ACTOR, "territories": [T_A1], "correlation_id": kw.pop("corr", None) or corr()}
    base.update(kw)
    return base


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'override.db'}")
    cs.apply_schema(engine)
    cs.apply_schema(engine)
    with engine.begin() as conn:
        conn.execute(text(_ENROLLMENTS))
        for pid, t in (("PAT-A", T_A1), ("PAT-D", T_B)):
            conn.execute(text("INSERT INTO enrollments (patient_id, display_name, programs, is_demo, municipality_id, ubs_id, microarea_id) "
                              "VALUES (:p, :n, '[]', 1, :m, :u, :a)"),
                         {"p": pid, "n": f"Sintético {pid}", "m": t["municipality_id"], "u": t["ubs_id"], "a": t["microarea_id"]})
    op.set_engine(engine)
    cs.record_alert({"alert_id": "ALT-PAT-A", "patient_id": "PAT-A", **T_A1, "alert_level": 3, "alert_type": "n2u_003",
                     "occurred_at": "2026-12-10T12:00:00+00:00", "source_ref": "r-a"}, actor="core:alert_matrix", source="ALERT_MATRIX")
    cs.record_alert({"alert_id": "ALT-PAT-D", "patient_id": "PAT-D", **T_B, "alert_level": 2, "alert_type": "n2u_003",
                     "occurred_at": "2026-12-10T12:00:00+00:00", "source_ref": "r-d"}, actor="core:alert_matrix", source="ALERT_MATRIX")
    try:
        yield engine
    finally:
        op.reset_engine()


def _alert(alert_id="ALT-PAT-A", scope=None):
    items, _ = cs.list_alerts([TerritoryScope(**(scope or T_A1))], alert_id=alert_id)
    return items[0] if items else None


def test_dismiss_override_resolve_require_reason_and_write_audit_trail(db):
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="DISMISS", actor_role="NURSE"))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="OVERRIDE", override_reason="READING_ERROR"))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="RESOLVE", reason_code="RESOLVED_CONTACT"))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="DISMISS", override_reason="OTHER", actor_role="NURSE"))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="DISMISS", override_reason="INVENTADO", actor_role="NURSE"))
    with pytest.raises(cs.CentralValidationError):
        cc.alert_command("ALT-PAT-A", _cmd(command="ACKNOWLEDGE", override_reason="READING_ERROR"))

    dismissed = cc.alert_command("ALT-PAT-A", _cmd(command="DISMISS", override_reason="SENSOR_FALSE_ALARM", actor_role="NURSE"))
    assert dismissed["status"] == "CLOSED" and dismissed["override_reason"] == "SENSOR_FALSE_ALARM"
    a = _alert()
    assert a["status"] == "CLOSED"
    assert "ALERT_DISMISSED" in [e["action"] for e in a["events"]]

    with db.connect() as conn:
        row = conn.execute(text("SELECT actor_ref, actor_role, rule_id, original_decision, original_status, "
                                "human_decision, override_reason, decided_at FROM ops_alert_overrides WHERE alert_id='ALT-PAT-A'")).mappings().fetchone()
    assert row["actor_ref"] == ACTOR and row["actor_role"] == "NURSE"
    assert row["rule_id"] == "n2u_003" and row["human_decision"] == "DISMISS"
    assert row["override_reason"] == "SENSOR_FALSE_ALARM" and row["original_status"] == "NEW"
    assert row["original_decision"].startswith("ALERT_MATRIX:n2u_003:")
    assert row["decided_at"]


def test_override_other_requires_short_note_and_replay_is_idempotent(db):
    c = corr()
    first = cc.alert_command("ALT-PAT-A", _cmd(command="OVERRIDE", correlation_id=c, override_reason="OTHER",
                                               actor_role="PHYSICIAN", note="Leitura inconsistente com o quadro estável."))
    again = cc.alert_command("ALT-PAT-A", _cmd(command="OVERRIDE", correlation_id=c, override_reason="OTHER",
                                               actor_role="PHYSICIAN", note="Leitura inconsistente com o quadro estável."))
    assert again["replayed"] and again["event_id"] == first["event_id"]
    with db.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM ops_alert_overrides WHERE alert_id='ALT-PAT-A'")).scalar_one()
    assert n == 1
    events = _alert()["events"]
    overridden = next(e for e in events if e["action"] == "ALERT_OVERRIDDEN")
    assert overridden["reason_code"] == "OTHER" and overridden["actor_professional_id"] == "prof-sint-1"


def test_override_outside_territory_and_http_permissions(db):
    with pytest.raises(cc.CentralNotFound):
        cc.alert_command("ALT-PAT-D", _cmd(command="DISMISS", override_reason="MOTION_ARTIFACT", actor_role="NURSE"))
    body = _cmd(command="DISMISS", override_reason="MOTION_ARTIFACT", actor_role="NURSE")
    assert client.post("/api/v1/alerts/ALT-PAT-A/commands", json=body).status_code in (401, 403)
    missing = client.post("/api/v1/alerts/ALT-PAT-A/commands",
                          json=_cmd(command="RESOLVE", reason_code="RESOLVED_FALSE_POSITIVE"), headers=WRITE)
    assert missing.status_code == 422
    ok = client.post("/api/v1/alerts/ALT-PAT-A/commands", json=body, headers=WRITE)
    assert ok.status_code == 200 and ok.json()["result"]["status"] == "CLOSED"
    catalog = client.get("/api/v1/alerts/override-reasons", headers=WRITE)
    assert catalog.status_code == 403
    assert list(cc.OVERRIDE_REASONS) == [
        "SENSOR_FALSE_ALARM", "MOTION_ARTIFACT", "ALREADY_EVALUATED_STABLE",
        "CONDUCT_ADJUSTED", "READING_ERROR", "OTHER",
    ]


def test_overrides_schema_is_idempotent_and_postgres_needs_confirm(db):
    cs.apply_schema(db)
    assert cs.overrides_schema_ready(db)

    class Fake:
        class dialect:
            name = "postgresql"

    with pytest.raises(op.OperationalDbUnavailable):
        cs.apply_schema(Fake())
