"""Garante que o subset vendido na imagem secure não fique defasado."""

from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "sync_secure_vendor.py"
VENDOR = ROOT / "saude_responsiva_secure" / "_vendor_src"
SECURE_APP = ROOT / "saude_responsiva_secure" / "app"

VENDORED_OPS = (
    "timestamps.py",
    "operational_patients.py",
    "patients_routes.py",
    "visits_routes.py",
    "central_store.py",
    "central_routes.py",
    "central_commands.py",
    "scorecard.py",
    "live_devices.py",
    "device_registry.py",
    "device_detail.py",
    "device_detail_routes.py",
    "device_patient_overrides.py",
    "device_link_reads.py",
    "device_link_ops.py",
    "patient_link_codes.py",
)
EXCLUDED_OPS = (
    "live_watch_bridge.py",
)

# Layout Docker: COPY _vendor_src/ → /app/src  +  COPY app/ → /app/app
# PYTHONPATH=/app  (sem o monorepo).
_SECURE_IMAGE_SMOKE = r"""
import inspect
import os

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("AUTH_DISABLED", "false")
os.environ.setdefault("APP_MODE", "secure")
os.environ.setdefault("SECRET_SALT", "test-salt-not-for-production-use-32c")

from src.ops.timestamps import stamp_ingest
from src.ops.operational_patients import list_patients
from src.ops.patients_routes import router as patients_router
from src.ops.device_registry import upsert_frame
from src.ops.live_devices import summarize_frame
from src.ops.device_detail_routes import router as device_detail_router

detail_paths = {getattr(r, "path", "") for r in device_detail_router.routes}
assert any("{device_id}" in p for p in detail_paths), detail_paths

assert callable(stamp_ingest)
assert callable(upsert_frame)
assert callable(summarize_frame)
sig = inspect.signature(list_patients)
for name in (
    "allowed_patient_ids",
    "territories",
    "require_defined_territory",
    "fail_closed_without_constraint",
):
    assert name in sig.parameters, name

route_paths = {getattr(r, "path", "") for r in patients_router.routes}
assert any(p.rstrip("/").endswith("/patients") or p.endswith("/patients") for p in route_paths), route_paths
assert any("{patient_id}" in p for p in route_paths), route_paths

from app.config import get_settings

get_settings.cache_clear()
from app.main import create_app
from fastapi.testclient import TestClient

application = create_app()
openapi_paths = set((application.openapi() or {}).get("paths") or {})
assert "/api/v1/patients" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/patients/{patient_id}" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/visits" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/alerts" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/scorecard" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/care-plans" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/care-transitions" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/wearables/ingest" in openapi_paths, sorted(openapi_paths)
assert "/api/v1/ops/devices/{device_id}" in openapi_paths, sorted(openapi_paths)

client = TestClient(application)
ingest = client.post(
    "/api/v1/wearables/ingest",
    headers={"X-API-Key": "ht_ingest_test_key_32chars_long_token"},
    json={"patient_id": "PAT-VENDOR-001", "heart_rate": 72.0},
)
assert ingest.status_code == 200, ingest.text
body = ingest.json()
assert body.get("patient_id") == "PAT-VENDOR-001"
assert body.get("timestamp")
assert body.get("received_at")

listed = client.get(
    "/api/v1/patients",
    headers={"X-API-Key": "ht_read_test_key_32chars_long_token"},
)
assert listed.status_code != 404, listed.text
assert listed.status_code == 200, listed.text
payload = listed.json()
assert payload.get("total") == 0
assert payload.get("items") == []
assert payload.get("patients") == []
print("secure-image-ops-ok")
"""


def test_vendor_src_matches_monorepo_subset():
    assert SCRIPT.is_file()
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_vendor_ops_manifest_is_minimal():
    ops_dir = VENDOR / "ops"
    assert ops_dir.is_dir()
    present = {p.name for p in ops_dir.glob("*.py")}
    assert present == set(VENDORED_OPS) | {"__init__.py"}
    for name in EXCLUDED_OPS:
        assert not (ops_dir / name).is_file(), name


def test_secure_image_pythonpath_imports_ops_and_registers_patients(tmp_path):
    """Cópia _vendor_src → src como o Dockerfile; monorepo fora do PYTHONPATH."""
    app_root = tmp_path / "app"
    shutil.copytree(VENDOR, app_root / "src")
    shutil.copytree(SECURE_APP, app_root / "app")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(app_root)
    env["ENVIRONMENT"] = "development"
    env["AUTH_DISABLED"] = "false"
    env["APP_MODE"] = "secure"
    result = subprocess.run(
        [sys.executable, "-c", _SECURE_IMAGE_SMOKE],
        cwd=str(app_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "secure-image-ops-ok" in (result.stdout or "")
    assert "src.ops indisponível" not in (result.stderr or "")


def test_vendored_list_patients_keeps_authz_before_pagination_signature():
    """Não enfraquecer o contrato do PR #8 no subset que a imagem leva."""
    import importlib.util

    path = VENDOR / "ops" / "operational_patients.py"
    spec = importlib.util.spec_from_file_location(
        "vendor_operational_patients", path
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    sig = inspect.signature(mod.list_patients)
    assert "allowed_patient_ids" in sig.parameters
    assert "fail_closed_without_constraint" in sig.parameters
    assert "require_defined_territory" in sig.parameters


VENDORED_RAG = (
    "text.py",
    "embeddings.py",
    "corpus.py",
    "lay.py",
    "retrieval.py",
    "faithfulness.py",
    "engine.py",
)

_RAG_IMAGE_SMOKE = r"""
import os

os.environ["ENVIRONMENT"] = "production"
os.environ["APP_MODE"] = "secure"
os.environ["SECRET_SALT"] = "test-salt-not-for-production-use-32c"
os.environ["ADMIN_API_KEY"] = "ht_admin_real_configured_secret_value_32"
os.environ["READ_API_KEY"] = "ht_read_real_configured_secret_value"
os.environ["INGEST_API_KEY"] = "ht_ingest_real_configured_secret_value"
os.environ["ALLOWED_PATIENT_IDS"] = "*"
os.environ["CLINICAL_RAG_ENABLED"] = "{flag}"

import importlib.util
assert importlib.util.find_spec("src.clinical_rag.evaluation") is None  # ouro não vai para a imagem

from app.main import create_app
from fastapi.testclient import TestClient

c = TestClient(create_app())
h = {{"X-API-Key": "ht_admin_real_configured_secret_value_32"}}
r = c.post("/api/v1/clinical-rag/query", json={{"question": "Qual a frequência cardíaca normal em repouso?"}}, headers=h)
if "{flag}" == "false":
    assert r.status_code == 404, r.text
else:
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "answered" and body["citations"] and body["requires_clinician_review"]
print("rag-image-ok")
"""


def _image_layout(tmp_path: Path) -> Path:
    """Mesmo layout do Dockerfile: _vendor_src → /app/src, _vendor_data → /app/data."""
    app_root = tmp_path / "app"
    shutil.copytree(VENDOR, app_root / "src")
    shutil.copytree(SECURE_APP, app_root / "app")
    shutil.copytree(ROOT / "saude_responsiva_secure" / "_vendor_data", app_root / "data")
    return app_root


def test_vendor_rag_manifest_is_minimal_and_has_corpus():
    rag_dir = VENDOR / "clinical_rag"
    assert {p.name for p in rag_dir.glob("*.py")} == set(VENDORED_RAG) | {"__init__.py"}
    assert not (rag_dir / "evaluation.py").exists()
    corpus = ROOT / "saude_responsiva_secure" / "_vendor_data" / "clinical_rag" / "corpus"
    assert len(list(corpus.glob("*.md"))) >= 9


def test_dockerfile_copies_vendored_rag_data_and_keeps_flag_off():
    text = (ROOT / "saude_responsiva_secure" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY --chown=appuser:appuser _vendor_data/ /app/data/" in text
    assert "ENV CLINICAL_RAG_ENABLED=false" in text


def _run_rag_smoke(tmp_path: Path, flag: str):
    app_root = _image_layout(tmp_path)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(app_root)
    for k in ("DATABASE_URL", "OPERATIONAL_DATABASE_URL"):
        env.pop(k, None)
    return subprocess.run(
        [sys.executable, "-c", _RAG_IMAGE_SMOKE.format(flag=flag)],
        cwd=str(app_root),
        env=env,
        capture_output=True,
        text=True,
    )


def test_secure_image_layout_rag_is_404_when_flag_off(tmp_path):
    result = _run_rag_smoke(tmp_path, "false")
    assert result.returncode == 0, result.stderr or result.stdout
    assert "rag-image-ok" in result.stdout


def test_secure_image_layout_rag_answers_with_citation_when_flag_on(tmp_path):
    result = _run_rag_smoke(tmp_path, "true")
    assert result.returncode == 0, result.stderr or result.stdout
    assert "rag-image-ok" in result.stdout


_SECURE_IMAGE_ACS_SMOKE = r"""
import os
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("AUTH_DISABLED", "false")
os.environ.setdefault("APP_MODE", "secure")
os.environ.setdefault("SECRET_SALT", "test-salt-not-for-production-use-32c")

from app.config import get_settings
get_settings.cache_clear()
from app.main import create_app
from fastapi.testclient import TestClient

application = create_app()
paths = set((application.openapi() or {}).get("paths") or {})
enabled = os.environ.get("ACS_API_ENABLED") == "true"
assert ("/api/v1/acs/me" in paths) is enabled, sorted(paths)
client = TestClient(application)
me = client.get("/api/v1/acs/me")
if enabled:
    # Sem Auth0 configurado/sem token: nunca 404 nem 200.
    assert me.status_code in (401, 403, 503), (me.status_code, me.text)
else:
    assert me.status_code == 404, me.status_code
invites_on = os.environ.get("ACS_INVITES_ENABLED") == "true"
assert ("/api/v1/admin/acs/invites" in paths) is invites_on, sorted(paths)
inv = client.get("/api/v1/admin/acs/invites")
# Sem chave admin: nunca 200. Desligado: 404.
assert inv.status_code == (401 if invites_on else 404), (inv.status_code, inv.text)
assert "/api/v1/wearables/ingest" in paths
print("secure-image-acs-ok", me.status_code)
"""


import pytest


@pytest.mark.parametrize("flag,invites_flag", [("true", "false"), ("false", "false"), ("true", "true")])
def test_secure_image_mounts_acs_only_with_flag(tmp_path, flag, invites_flag):
    app_root = tmp_path / "app"
    shutil.copytree(VENDOR, app_root / "src")
    shutil.copytree(SECURE_APP, app_root / "app")
    env = os.environ.copy()
    env.update(
        PYTHONPATH=str(app_root),
        ENVIRONMENT="development",
        AUTH_DISABLED="false",
        APP_MODE="secure",
        ACS_API_ENABLED=flag,
        ACS_INVITES_ENABLED=invites_flag,
    )
    for name in ("ACS_AUTH0_DOMAIN", "ACS_AUTH0_AUDIENCE", "AUTH0_DOMAIN", "DATABASE_URL"):
        env.pop(name, None)
    result = subprocess.run(
        [sys.executable, "-c", _SECURE_IMAGE_ACS_SMOKE],
        cwd=str(app_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "secure-image-acs-ok" in result.stdout
    assert "src.acs indisponível" not in (result.stderr or "")


_MATRIX_CATALOG_SMOKE = r"""
from src.clinical_intelligence.alert_matrix_rules import rules_catalog

rules = {r["rule_id"]: r for r in rules_catalog()}
assert rules["n2u_034"]["severity"] == "critico", rules["n2u_034"]
assert rules["n2u_031"]["severity"] == "moderado", rules["n2u_031"]
assert rules["n2u_030"]["severity"] == "leve", rules["n2u_030"]
assert not rules["n2u_034"]["name"].startswith("Possível padrão clínico"), rules["n2u_034"]["name"]
print("secure-image-matrix-ok")
"""


def test_secure_image_ships_matrix_catalog(tmp_path):
    """Layout do Dockerfile (src + data em /app, cwd /app): a matriz usa o catálogo real, não o padrão leve."""
    app_root = tmp_path / "app"
    shutil.copytree(VENDOR, app_root / "src")
    shutil.copytree(ROOT / "saude_responsiva_secure" / "_vendor_data", app_root / "data")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(app_root)
    result = subprocess.run(
        [sys.executable, "-c", _MATRIX_CATALOG_SMOKE],
        cwd=str(app_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "secure-image-matrix-ok" in (result.stdout or "")
