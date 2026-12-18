"""Scorecard agregado por município/UBS: auth, território, zeros e ausência de PII."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.api_server import app
from src.ops import central_commands as cc
from src.ops import central_store as cs
from src.ops import operational_patients as op
from src.ops.scorecard import PII_KEYS, build_scorecard, parse_window_days
from src.ops.operational_patients import TerritoryScope

client = TestClient(app)
READ = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
WRITE = {"X-API-Key": "ht_care_write_test_key_32chars_token"}

T_A1 = {"municipality_id": "mun-a", "ubs_id": "ubs-1", "microarea_id": "ma-1"}
T_EMPTY = {"municipality_id": "mun-z", "ubs_id": "ubs-0", "microarea_id": "ma-0"}

_ENROLLMENTS = """CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, programs TEXT,
 diseases TEXT, is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, created_at TEXT, updated_at TEXT)"""
_READINGS = """CREATE TABLE wearable_readings (reading_id TEXT PRIMARY KEY, patient_id TEXT NOT NULL, device_id TEXT NOT NULL,
 metric_type TEXT NOT NULL, value REAL, unit TEXT, measured_at TEXT, received_at TEXT NOT NULL)"""
_PLANS = """CREATE TABLE wa_care_plans (care_plan_id TEXT PRIMARY KEY, patient_ref TEXT NOT NULL, patient_id_enc TEXT NOT NULL,
 origin TEXT NOT NULL, status TEXT NOT NULL, hospitalization_id TEXT, transition_id TEXT, plan_version INTEGER NOT NULL DEFAULT 1,
 responsible_professional_id TEXT NOT NULL, timezone TEXT, created_by TEXT NOT NULL, created_at TEXT, updated_at TEXT)"""


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'scorecard.db'}")
    cs.apply_schema(engine)
    with engine.begin() as conn:
        conn.execute(text(_ENROLLMENTS))
        conn.execute(text(_READINGS))
        conn.execute(text(_PLANS))
        conn.execute(text("INSERT INTO enrollments (patient_id, display_name, phone, programs, is_demo, municipality_id, ubs_id, microarea_id) "
                          "VALUES ('PAT-A', 'Sintético PAT-A', '5500000000000', '[]', 1, 'mun-a', 'ubs-1', 'ma-1')"))
        conn.execute(text("INSERT INTO wearable_readings (reading_id, patient_id, device_id, metric_type, value, unit, measured_at, received_at) "
                          "VALUES ('r1', 'PAT-A', 'dev-sint', 'heart_rate', 80, 'bpm', '2026-12-17T10:00:00+00:00', '2026-12-17T10:00:00+00:00')"))
        conn.execute(text("INSERT INTO wa_care_plans (care_plan_id, patient_ref, patient_id_enc, origin, status, plan_version, "
                          "responsible_professional_id, created_by, created_at, updated_at) VALUES "
                          "('CP-DONE', 'PAT-A', 'enc', 'PERSONALIZED', 'COMPLETED', 2, 'prof-1', 'prof-1', "
                          "'2026-12-01T10:00:00+00:00', '2026-12-16T10:00:00+00:00')"))
    op.set_engine(engine)
    cs.record_alert({"alert_id": "ALT-SC-1", "patient_id": "PAT-A", **T_A1, "alert_level": 3, "alert_type": "n2u_003",
                     "occurred_at": "2026-12-15T12:00:00+00:00", "received_at": "2026-12-15T12:00:00+00:00",
                     "source_ref": "r-sc-1"}, actor="core:alert_matrix", source="ALERT_MATRIX")
    cc.alert_command("ALT-SC-1", {"actor_ref": "web:prof-sint-1", "territories": [T_A1], "correlation_id": "corr-sc-1",
                                  "command": "REFER", "reason_code": "REFER_RT"})
    cc.alert_command("ALT-SC-1", {"actor_ref": "web:prof-sint-1", "territories": [T_A1], "correlation_id": "corr-sc-2",
                                  "command": "DISMISS", "override_reason": "MOTION_ARTIFACT", "actor_role": "NURSE"})
    try:
        yield engine
    finally:
        op.reset_engine()


def _walk_keys(payload):
    if isinstance(payload, dict):
        yield from payload
        for v in payload.values():
            yield from _walk_keys(v)
    elif isinstance(payload, list):
        for item in payload:
            yield from _walk_keys(item)


def test_scorecard_aggregates_without_pii_and_empty_territory_is_zeros(db):
    payload = build_scorecard([TerritoryScope("mun-a")], days=30)
    assert payload["pii"] is False and payload["aggregated"] is True
    totals = payload["totals"]
    assert totals["active_patients"] == 1
    assert totals["alerts_generated"] == 1
    assert totals["alerts_escalated"] >= 1
    assert totals["overrides"] == 1
    assert totals["override_reasons"]["MOTION_ARTIFACT"] == 1
    assert totals["false_alarm_overrides"] == 1
    assert totals["follow_up"]["care_plans_completed"] == 1
    blob = json.dumps(payload)
    assert "PAT-A" not in blob and "Sintético" not in blob and "5500000000000" not in blob
    assert PII_KEYS.isdisjoint(set(_walk_keys(payload)))

    empty = build_scorecard([TerritoryScope(**T_EMPTY)], days=30)
    assert empty["empty"] is True
    assert empty["totals"]["active_patients"] == 0
    assert empty["totals"]["alerts_generated"] == 0
    assert empty["totals"]["overrides"] == 0
    assert empty["groups"][0]["empty"] is True


def test_scorecard_http_auth_territory_and_window(db):
    assert client.get("/api/v1/scorecard?municipality_id=mun-a").status_code == 401
    assert client.get("/api/v1/scorecard", headers=READ).status_code == 422
    ok = client.get("/api/v1/scorecard?municipality_id=mun-a&days=30", headers=READ)
    assert ok.status_code == 200
    body = ok.json()
    assert body["totals"]["overrides"] == 1
    assert "patient_id" not in ok.text and "PAT-A" not in ok.text

    assert client.get("/api/v1/ops/scorecard?municipality_id=mun-a").status_code == 401
    assert client.get("/api/v1/ops/scorecard?municipality_id=mun-a", headers=WRITE).status_code == 403


def test_scorecard_window_validation():
    assert parse_window_days(None) == 30
    with pytest.raises(ValueError):
        parse_window_days(0)
    with pytest.raises(ValueError):
        parse_window_days(400)
    with pytest.raises(ValueError):
        build_scorecard([], days=30)


def test_scorecard_without_database_returns_503():
    op.reset_engine()
    res = client.get("/api/v1/scorecard?municipality_id=mun-a", headers=READ)
    assert res.status_code == 503
    assert "postgres" not in res.text.lower() and "DATABASE" not in res.text


def test_scorecard_dashboard_js_suite():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node") or shutil.which("nodejs")
    assert node, "node is required to verify dashboard/scorecard.js"
    script = Path(__file__).resolve().parent / "js" / "test_scorecard.js"
    result = subprocess.run([node, str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
