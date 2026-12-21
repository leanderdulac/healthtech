"""Geração Hígia e resgate pelo App Paciente de códigos de vínculo.

Geração: care_plan:write ou admin (mesmo critério de wearable_device_links).
Resgate: X-API-Key com wearables:write, igual ao ingest.
Respostas e erros sem PII e sem o código em claro no resgate.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.security.auth import (
    CARE_PLAN_WRITE_SCOPE,
    api_key_header,
    get_key_scopes,
    mask_api_key,
    require_scope,
    verify_api_key,
)
from src.ops.patient_link_codes import LinkCodeError, generate_link_code, redeem_link_code

router = APIRouter(tags=["wearables"])


class LinkCodeCreate(BaseModel):
    ttl_hours: Optional[int] = Field(default=None)


class LinkCodeRedeem(BaseModel):
    code: str = Field(..., min_length=1, max_length=32)
    device_id: str = Field(default="", max_length=512)


def _require_any(*needed: str):
    async def dependency(
        request: Request,
        x_api_key: Optional[str] = Security(api_key_header),
        settings: Settings = Depends(get_settings),
    ) -> str:
        from app.security.auth import _resolve_credential

        key = _resolve_credential(
            request,
            x_api_key,
            needed[0],
            lambda value: verify_api_key(value, settings),
            lambda value: get_key_scopes(value, settings),
        )
        if settings.is_auth_disabled:
            return key or "dev_bypass_key"
        if not key or not verify_api_key(key, settings):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key inválida ou ausente.")
        scopes = get_key_scopes(key, settings)
        if "admin" in scopes or any(scope in scopes for scope in needed):
            return key
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso proibido. Escopo insuficiente para esta operação.",
        )

    return dependency


def _http(exc: LinkCodeError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"error_code": exc.code})


def _load_active_patient(patient_id: str) -> dict[str, Any]:
    from src.ops.operational_patients import OperationalDbUnavailable, get_patient

    try:
        patient = get_patient(patient_id)
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail={"error_code": "LINK_CODE_STORE_UNAVAILABLE"}) from exc
    if patient is None:
        raise HTTPException(status_code=404, detail={"error_code": "PATIENT_NOT_FOUND"})
    if patient.get("archived"):
        raise HTTPException(status_code=410, detail={"error_code": "PATIENT_ARCHIVED"})
    return patient


@router.post("/api/v1/patients/{patient_id}/link-code", status_code=201)
def higia_create_link_code(
    patient_id: str,
    body: LinkCodeCreate | None = None,
    api_key: str = Depends(_require_any(CARE_PLAN_WRITE_SCOPE)),
):
    _load_active_patient(patient_id)
    ttl = None if body is None else body.ttl_hours
    try:
        return generate_link_code(
            patient_id=patient_id,
            created_by=mask_api_key(api_key),
            ttl_hours=ttl,
        )
    except LinkCodeError as exc:
        raise _http(exc) from exc


@router.post("/api/v1/wearables/link-codes/redeem")
def redeem_patient_link_code(
    body: LinkCodeRedeem,
    api_key: str = Depends(require_scope("wearables:write")),
):
    try:
        return redeem_link_code(
            code=body.code,
            device_id=body.device_id,
            created_by=mask_api_key(api_key),
        )
    except LinkCodeError as exc:
        raise _http(exc) from exc
