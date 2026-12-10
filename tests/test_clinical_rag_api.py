"""Rotas /api/v1/clinical-rag na API secure: flag, escopo e recusa de PHI."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SECURE = ROOT / "saude_responsiva_secure"
if str(SECURE) not in sys.path:
    sys.path.insert(0, str(SECURE))

from app.api import clinical_rag  # noqa: E402
from app.config import Settings, get_settings  # noqa: E402

ADMIN = "ht_admin_real_configured_secret_value_32"
READ = "ht_read_real_configured_secret_value"


def _client(enabled: bool) -> TestClient:
    settings = Settings(
        environment="production",
        auth_disabled=False,
        admin_api_key=ADMIN,
        read_api_key=READ,
        clinical_rag_enabled=enabled,
    )
    app = FastAPI()
    app.include_router(clinical_rag.router)
    app.dependency_overrides[get_settings] = lambda: settings
    clinical_rag.reset_engine_cache()
    return TestClient(app)


def test_disabled_by_default_returns_404():
    assert Settings().clinical_rag_enabled is False
    c = _client(False)
    r = c.post("/api/v1/clinical-rag/query", json={"question": "O que é NEWS2?"}, headers={"X-API-Key": ADMIN})
    assert r.status_code == 404


def test_requires_admin_scope():
    c = _client(True)
    r = c.post("/api/v1/clinical-rag/query", json={"question": "O que é NEWS2?"}, headers={"X-API-Key": READ})
    assert r.status_code == 403
    r = c.post("/api/v1/clinical-rag/query", json={"question": "O que é NEWS2?"})
    assert r.status_code == 401


def test_answer_with_citation_when_enabled():
    c = _client(True)
    r = c.post(
        "/api/v1/clinical-rag/query",
        json={"question": "Quais parâmetros compõem o NEWS2?"},
        headers={"X-API-Key": ADMIN},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "answered"
    assert body["citations"] and body["requires_clinician_review"] is True
    s = c.get("/api/v1/clinical-rag/status", headers={"X-API-Key": ADMIN}).json()
    assert s["generator"] == "extrativo" and s["n_docs"] >= 9


def test_patient_data_refused_and_not_logged(caplog):
    c = _client(True)
    q = "Paciente CPF 123.456.789-09 está com PA 170/100"
    with caplog.at_level("INFO"):
        r = c.post("/api/v1/clinical-rag/query", json={"question": q}, headers={"X-API-Key": ADMIN})
    body = r.json()
    assert body["status"] == "refused" and body["refusal_reason"] == "possivel_dado_paciente"
    assert "123.456.789-09" not in caplog.text


@pytest.mark.parametrize("q", ["", "ab", "x" * 501])
def test_question_length_validation(q):
    c = _client(True)
    r = c.post("/api/v1/clinical-rag/query", json={"question": q}, headers={"X-API-Key": ADMIN})
    assert r.status_code == 422
