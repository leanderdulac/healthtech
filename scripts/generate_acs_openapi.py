#!/usr/bin/env python3
"""Regera docs/contracts/acs-api-v1.yaml a partir de src/acs/routes.py.

Uso: python scripts/generate_acs_openapi.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "saude_responsiva_secure"))
os.environ["ACS_API_ENABLED"] = "true"

import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from src.acs.routes import include_acs_routes  # noqa: E402

ERRORS = {
    "401": "Bearer ausente/inválido (ACS_BEARER_REQUIRED, ACS_TOKEN_INVALID)",
    "403": "Sem papel acs, sem lotação ou fora do território (ACS_ROLE_REQUIRED, ACS_ASSIGNMENT_REQUIRED, ACS_TERRITORY_FORBIDDEN, ACS_INVITE_EXPIRED, ACS_ACCESS_REVOKED)",
    "404": "Flag desligada, recurso inexistente ou fora do território (não confirma existência)",
    "503": "Auth/armazenamento indisponível ou não configurado",
}
CONFLICT = "ACS_IDEMPOTENCY_KEY_REUSED, ACS_REGISTRY_VERSION_CONFLICT, ACS_VISIT_STATE_CONFLICT, ACS_DEVICE_BOUND_TO_OTHER_PATIENT, ACS_HOSPITALIZATION_ALREADY_OPEN, ACS_HOSPITALIZATION_STATE_CONFLICT, ACS_PROFESSIONAL_DUPLICATE, ACS_PROFESSIONAL_VERSION_CONFLICT"


def main() -> int:
    app = FastAPI(
        title="Next2U Core — API do ACS",
        version="1.0.0-draft",
        description=(
            "DRAFT. Contrato da API do tablet ACS no HealthTech Core. Atrás de ACS_API_ENABLED (desligada por padrão). "
            "Ver docs/contracts/ACS_API_V1.md. Autenticação: Bearer (access token Auth0, audience da API ACS, papel `acs`). "
            'Mutações exigem Idempotency-Key; PATCH de paciente exige If-Match: "{registry_version}".'
        ),
    )
    include_acs_routes(app)
    spec = app.openapi()
    schemes = spec["components"].setdefault("securitySchemes", {})
    schemes["acsBearer"] = {
        "type": "http", "scheme": "bearer", "bearerFormat": "JWT",
        "description": "Access token Auth0 (RS256) emitido para a API do ACS via Authorization Code + PKCE no app nativo.",
    }
    schemes["adminApiKey"] = {"type": "apiKey", "in": "header", "name": "X-API-Key"}
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            is_admin = path.startswith("/api/v1/admin/")
            clinic_edit = path == "/api/v1/acs/patients/{patient_id}" and method in ("get", "patch")
            if is_admin:
                op["security"] = [{"adminApiKey": []}]
            elif clinic_edit:
                op["security"] = [{"acsBearer": []}, {"adminApiKey": []}]
            else:
                op["security"] = [{"acsBearer": []}]
            if not is_admin:
                op.setdefault("responses", {}).update({k: {"description": v} for k, v in ERRORS.items()})
                if method in ("post", "patch", "put"):
                    op["responses"]["409"] = {"description": CONFLICT}
    out = ROOT / "docs" / "contracts" / "acs-api-v1.yaml"
    out.write_text(
        "# GERADO por scripts/generate_acs_openapi.py a partir de src/acs/routes.py (não editar à mão). DRAFT.\n"
        + yaml.safe_dump(spec, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    print(f"{out.relative_to(ROOT)}: {len(spec['paths'])} paths")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
