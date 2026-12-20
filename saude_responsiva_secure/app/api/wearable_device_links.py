"""Vínculo operacional relógio↔paciente ACS para o prontuário.

Rotas autenticadas, payload sem PII. Mutação exige care_plan:write ou admin.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security, status
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.security.auth import (
    CARE_PLAN_WRITE_SCOPE,
    api_key_header,
    get_key_scopes,
    mask_api_key,
    verify_api_key,
)
from src.ops.device_link_ops import bind_device, list_devices_for_link, unbind_device

router = APIRouter(prefix="/api/v1/wearables", tags=["wearables"])


class LinkIn(BaseModel):
    patient_id: str = Field(..., min_length=3, max_length=64)
    motivo: Optional[str] = Field(default=None, max_length=500)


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


def _require_read_or_ops(api_key: str = Depends(_require_any("wearables:read", CARE_PLAN_WRITE_SCOPE))) -> str:
    return api_key


def _require_ops_write(api_key: str = Depends(_require_any(CARE_PLAN_WRITE_SCOPE))) -> str:
    return api_key


@router.get("/devices/unlinked")
def list_unlinked_devices(
    status_filter: str = Query(default="needs_action", alias="status"),
    limit: int = Query(default=200, ge=1, le=500),
    api_key: str = Depends(_require_read_or_ops),
):
    """Relógios com leitura recente sem vínculo ACS, ou com vínculo diferente.

    Sem PII: device_id, horários, ids técnicos, modelo e bateria.
    """
    _ = api_key
    try:
        return list_devices_for_link(status=status_filter, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/devices/{device_id}/link")
@router.post("/devices/{device_id}/link")
def link_device(
    device_id: str,
    body: LinkIn,
    api_key: str = Depends(_require_ops_write),
):
    try:
        return bind_device(
            device_id=device_id,
            patient_id=body.patient_id,
            created_by=mask_api_key(api_key),
            motivo=body.motivo,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.delete("/devices/{device_id}/link")
def unlink_device(
    device_id: str,
    _api_key: str = Depends(_require_ops_write),
):
    try:
        return unbind_device(device_id=device_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc