"""Ingest da API secure → matriz → Central. A Central nunca derruba nem bloqueia a ingestão."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

SECURE_ROOT = Path(__file__).resolve().parents[1] / "saude_responsiva_secure"
if str(SECURE_ROOT) not in sys.path:
    sys.path.insert(0, str(SECURE_ROOT))

os.environ["ENVIRONMENT"] = "development"
os.environ["AUTH_DISABLED"] = "false"
os.environ["APP_MODE"] = "secure"
os.environ.setdefault("SECRET_SALT", "test-salt-not-for-production-use-32c")

from app.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import telemetry_store  # noqa: E402
from src.ops import central_store as cs  # noqa: E402
from src.ops import operational_patients as op  # noqa: E402

INGEST = {"X-API-Key": "ht_ingest_test_key_32chars_long_token"}


@pytest.fixture
def setup(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'central.db'}")
    cs.apply_schema(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE enrollments (patient_id TEXT PRIMARY KEY, display_name TEXT, is_demo INTEGER, "
                          "municipality_id TEXT, ubs_id TEXT, microarea_id TEXT, programs TEXT, updated_at TEXT)"))
        conn.execute(text("INSERT INTO enrollments (patient_id, display_name, is_demo, municipality_id, ubs_id, microarea_id) "
                          "VALUES ('SYN-MATRIX-1', 'Sintético', 1, 'mun-a', 'ubs-1', 'ma-1')"))
    op.set_engine(engine)
    get_settings.cache_clear()
    telemetry_store.clear_all()
    with TestClient(create_app()) as client:
        yield client, engine
    telemetry_store.clear_all()
    get_settings.cache_clear()
    op.reset_engine()


def _post(client, spo2, ts, rid):
    return client.post("/api/v1/wearables/ingest", headers=INGEST, json={
        "patient_id": "SYN-MATRIX-1", "device_id": "VE30-SYN", "heart_rate": 80.0, "spo2": spo2,
        "timestamp": ts, "client_reading_id": rid})


def _levels(engine):
    with engine.connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT alert_level FROM ops_alerts"))]


def test_real_matrix_critico_opens_one_alert_and_leve_does_not(setup):
    client, engine = setup
    assert _post(client, 95.0, "2026-12-10T12:00:00Z", "leve-1").status_code == 200
    assert _levels(engine) == []  # leve isolada: só histórico
    res = _post(client, 85.0, "2026-12-10T12:10:00Z", "crit-1")
    assert res.status_code == 200 and res.json()["clinical_alerts"]["severity"] == "critico"
    assert _levels(engine) == [3]
    assert _post(client, 86.0, "2026-12-10T12:20:00Z", "crit-2").status_code == 200
    assert _post(client, 85.0, "2026-12-10T12:10:00Z", "crit-1").json()["ingest_status"] == "duplicate"
    assert _levels(engine) == [3]  # repetição não duplica


def test_central_failure_never_breaks_ingest(setup, monkeypatch):
    client, engine = setup

    def boom(*a, **k):
        raise RuntimeError("banco fora")

    monkeypatch.setattr(cs, "ingest_matrix_result", boom)
    res = _post(client, 85.0, "2026-12-10T13:00:00Z", "crit-x")
    assert res.status_code == 200 and res.json()["ingest_status"] == "accepted"
    assert _levels(engine) == []


def test_kill_switch_off(setup, monkeypatch):
    client, engine = setup
    monkeypatch.setenv("CENTRAL_MATRIX_ALERTS", "off")
    assert _post(client, 85.0, "2026-12-10T14:00:00Z", "crit-y").status_code == 200
    assert _levels(engine) == []
