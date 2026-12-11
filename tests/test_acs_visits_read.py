"""GET /api/v1/visits — leitura de acs_visits filtrada por território (dados sintéticos)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from src.api_server import app
from src.ops import operational_patients as op
from src.ops.operational_patients import TerritoryScope
from src.ops.visits_routes import list_visits

client = TestClient(app)
READ_HEADERS = {"X-API-Key": "ht_read_test_key_32chars_long_token"}
INGEST_HEADERS = {"X-API-Key": "ht_ingest_test_key_32chars_long_token"}

_VISITS = """
CREATE TABLE acs_visits (
    visit_id TEXT PRIMARY KEY, patient_id TEXT NOT NULL, municipality_id TEXT NOT NULL,
    ubs_id TEXT NOT NULL, microarea_id TEXT NOT NULL, scheduled_for TEXT NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT, completed_at TEXT,
    outcome TEXT, report TEXT, version INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL,
    created_at TEXT, updated_at TEXT
)
"""
_ENROLLMENTS = """
CREATE TABLE enrollments (
    patient_id TEXT PRIMARY KEY, display_name TEXT, phone TEXT, programs TEXT, diseases TEXT,
    is_demo INTEGER DEFAULT 0, municipality_id TEXT, ubs_id TEXT, microarea_id TEXT,
    created_at TEXT, updated_at TEXT
)
"""


@pytest.fixture
def visits_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'visits.db'}")
    visits = [
        ("VIS-1", "PAT-A", "mun-a", "ubs-1", "ma-1", "2026-12-10", "ROUTINE", "SCHEDULED", None, None, None),
        ("VIS-2", "PAT-B", "mun-a", "ubs-1", "ma-2", "2026-12-11", "FOLLOW_UP", "IN_PROGRESS", "2026-12-11T10:00:00", None, None),
        ("VIS-3", "PAT-C", "mun-a", "ubs-2", "ma-1", "2026-12-12", "ROUTINE", "COMPLETED", "2026-12-12T09:00:00", "2026-12-12T09:30:00", "ciphertext-sintetico"),
        ("VIS-4", "PAT-D", "mun-b", "ubs-9", "ma-1", "2026-12-09", "ROUTINE", "SCHEDULED", None, None, None),
        ("VIS-5", "PAT-X", "mun-a", "ubs-1", "ma-1", "2026-12-13", "ROUTINE", "SCHEDULED", None, None, None),
    ]
    with engine.begin() as conn:
        conn.execute(text(_VISITS))
        conn.execute(text(_ENROLLMENTS))
        for pid, mun, ubs in [("PAT-A", "mun-a", "ubs-1"), ("PAT-B", "mun-a", "ubs-1"), ("PAT-C", "mun-a", "ubs-2"), ("PAT-D", "mun-b", "ubs-9")]:
            conn.execute(text("INSERT INTO enrollments (patient_id, display_name, phone, programs, diseases, is_demo, municipality_id, ubs_id) "
                              "VALUES (:p, :n, '5500000000000', '[\"has\"]', '[]', 1, :m, :u)"), {"p": pid, "n": f"Sintético {pid}", "m": mun, "u": ubs})
        for v in visits:
            conn.execute(text("INSERT INTO acs_visits (visit_id, patient_id, municipality_id, ubs_id, microarea_id, scheduled_for, kind, status, "
                              "started_at, completed_at, report, outcome, created_by, created_at, updated_at) VALUES "
                              "(:a, :b, :c, :d, :e, :f, :g, :h, :i, :j, :k, :o, 'acs_x', '2026-12-01T00:00:00', '2026-12-01T00:00:00')"),
                         dict(zip("abcdefghijk", v), o="COMPLETED" if v[7] == "COMPLETED" else None))
    op.set_engine(engine)
    try:
        yield engine
    finally:
        op.reset_engine()


def test_requires_key_scope_and_territory(visits_db):
    assert client.get("/api/v1/visits?municipality_id=mun-a").status_code == 401
    assert client.get("/api/v1/visits?municipality_id=mun-a", headers=INGEST_HEADERS).status_code == 403
    assert client.get("/api/v1/visits", headers=READ_HEADERS).status_code == 422
    assert client.get("/api/v1/visits?ubs_id=ubs-1", headers=READ_HEADERS).status_code == 400
    assert client.get("/api/v1/visits?municipality_id=mun-a&status=DONE", headers=READ_HEADERS).status_code == 400


def test_municipal_scope_lists_only_that_municipality_ordered(visits_db):
    res = client.get("/api/v1/visits?municipality_id=mun-a", headers=READ_HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 4 and body["limit"] == 50 and body["offset"] == 0
    assert [v["visit_id"] for v in body["items"]] == ["VIS-1", "VIS-2", "VIS-3", "VIS-5"]
    done = body["items"][2]
    assert done["status"] == "COMPLETED" and done["report_received"] is True and "report" not in done
    assert body["items"][0]["report_received"] is False
    assert body["items"][0]["patient"]["display_name"] == "Sintético PAT-A"
    assert "phone" not in body["items"][0]["patient"]
    assert body["items"][3]["patient"] is None  # sem cadastro: não inventa paciente


def test_unit_microarea_status_visit_id_and_pagination(visits_db):
    ubs = client.get("/api/v1/visits?municipality_id=mun-a&ubs_id=ubs-1&limit=1&offset=1", headers=READ_HEADERS).json()
    assert ubs["total"] == 3 and [v["visit_id"] for v in ubs["items"]] == ["VIS-2"]
    micro = client.get("/api/v1/visits?municipality_id=mun-a&ubs_id=ubs-1&microarea_id=ma-2", headers=READ_HEADERS).json()
    assert [v["visit_id"] for v in micro["items"]] == ["VIS-2"]
    union = client.get("/api/v1/visits?municipality_id=mun-a&ubs_id=ubs-2&municipality_id=mun-b", headers=READ_HEADERS).json()
    assert [v["visit_id"] for v in union["items"]] == ["VIS-4", "VIS-3"]
    sched = client.get("/api/v1/visits?municipality_id=mun-a&status=SCHEDULED", headers=READ_HEADERS).json()
    assert sched["total"] == 2
    one = client.get("/api/v1/visits?municipality_id=mun-a&visit_id=VIS-3", headers=READ_HEADERS).json()
    assert one["total"] == 1 and one["items"][0]["visit_id"] == "VIS-3"
    outside = client.get("/api/v1/visits?municipality_id=mun-a&visit_id=VIS-4", headers=READ_HEADERS).json()
    assert outside == {"items": [], "total": 0, "limit": 50, "offset": 0}


def test_fail_closed_without_territory_and_without_db():
    assert list_visits([]) == ([], 0)
    op.reset_engine()
    res = client.get("/api/v1/visits?municipality_id=mun-a", headers=READ_HEADERS)
    assert res.status_code == 503
    assert "DATABASE" not in res.text and "postgres" not in res.text.lower()


def test_list_visits_function_scopes(visits_db):
    items, total = list_visits([TerritoryScope("mun-b")])
    assert total == 1 and items[0]["visit_id"] == "VIS-4"


def test_encrypted_display_name_is_opened_like_patients_and_central(visits_db, monkeypatch):
    import base64
    import os as _os
    import sys
    from pathlib import Path

    secure = Path(__file__).resolve().parents[1] / "saude_responsiva_secure"
    if str(secure) not in sys.path:
        sys.path.insert(0, str(secure))
    from app.security import field_crypto

    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", base64.b64encode(_os.urandom(32)).decode())
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY_ID", "v1")
    monkeypatch.setenv("FIELD_BLIND_INDEX_KEY", base64.b64encode(_os.urandom(32)).decode())
    monkeypatch.delenv("FIELD_ENCRYPTION_KEYS", raising=False)
    monkeypatch.delenv("FIELD_ENCRYPTION_KMS_KEY", raising=False)
    field_crypto.reset_cache()
    try:
        token = field_crypto.protect("Sintético cifrado", aad="enrollment.display_name")
        assert token.startswith("enc1:")
        with visits_db.begin() as conn:
            conn.execute(text("UPDATE enrollments SET display_name = :t WHERE patient_id = 'PAT-A'"), {"t": token})
        items, _ = list_visits([TerritoryScope("mun-a", "ubs-1", "ma-1")])
        by_patient = {i["patient_id"]: i for i in items}
        assert by_patient["PAT-A"]["patient"]["display_name"] == "Sintético cifrado"
        res = client.get("/api/v1/visits?municipality_id=mun-a&ubs_id=ubs-1&microarea_id=ma-1", headers=READ_HEADERS)
        assert res.status_code == 200 and "enc1:" not in res.text
        # Token adulterado: falha fechado (503), nunca devolve o texto cifrado.
        with visits_db.begin() as conn:
            conn.execute(text("UPDATE enrollments SET display_name = :t WHERE patient_id = 'PAT-A'"), {"t": token[:-4] + "AAAA"})
        bad = client.get("/api/v1/visits?municipality_id=mun-a&ubs_id=ubs-1&microarea_id=ma-1", headers=READ_HEADERS)
        assert bad.status_code == 503 and "enc1:" not in bad.text
    finally:
        field_crypto.reset_cache()
