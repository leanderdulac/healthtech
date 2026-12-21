"""GET /api/v1/patients — cadastro operacional (PostgreSQL).

Listagem autorizada aplica allow-list e/ou território no acesso a dados
**antes** de LIMIT/OFFSET. Sem restrição, a chave não-admin não recebe
páginas globais (fail-closed).

Arquivar/reativar é soft-delete auditado: o prontuário permanece, sai da
lista ativa e libera o CPF para um cadastro novo.
"""

from __future__ import annotations

import os
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator

from src.ops.operational_patients import (
    ArchiveSchemaMissing,
    InvalidTerritoryScope,
    OperationalDbUnavailable,
    PatientNotFound,
    archive_patient,
    get_patient,
    list_patients,
    parse_allowed_patient_ids,
    parse_territory_scopes,
    unarchive_patient,
)

try:
    from app.security.auth import (
        api_key_header,
        check_patient_authorization,
        get_key_scopes,
        mask_api_key,
        require_patient_access,
        require_scope,
        verify_api_key,
    )
except ImportError:
    from src.security.auth import (
        api_key_header,
        check_patient_authorization,
        get_key_scopes,
        mask_api_key,
        require_patient_access,
        require_scope,
        verify_api_key,
    )

router = APIRouter(prefix="/api/v1", tags=["patients"])

_WRITE_SCOPES = frozenset({"admin", "care_plan:write"})
_api_key_header = api_key_header if api_key_header is not None else APIKeyHeader(
    name="X-API-Key", auto_error=False
)


class PatientArchiveIn(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=240)

    @field_validator("reason")
    @classmethod
    def _trim_reason(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        text = value.strip()
        return text or None


def _unavailable(exc: OperationalDbUnavailable) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail=(
            "Cadastro operacional indisponível. "
            "Configure DATABASE_URL no FastAPI (PostgreSQL operacional). "
            f"({exc})"
        ),
    )


def _list_payload(patients, total: int, limit: int, offset: int) -> dict:
    return {
        "items": patients,
        "patients": patients,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _scopes_of(api_key: str):
    try:
        return get_key_scopes(api_key)
    except TypeError:
        return get_key_scopes(api_key, None)


def _verify_key(api_key: Optional[str]) -> bool:
    try:
        return bool(verify_api_key(api_key))
    except TypeError:
        return bool(verify_api_key(api_key, None))


def _auth_disabled() -> bool:
    try:
        from app.config import get_settings

        return bool(get_settings().is_auth_disabled)
    except Exception:
        try:
            from src.security.auth import auth_disabled

            return bool(auth_disabled())
        except Exception:
            return False


def _patient_allowed(api_key: str, patient_id: str) -> bool:
    try:
        return bool(check_patient_authorization(api_key, patient_id))
    except TypeError:
        return bool(check_patient_authorization(api_key, patient_id, None))


async def require_patient_write_access(
    patient_id: str,
    request: Request,
    x_api_key: Optional[str] = Security(_api_key_header),
) -> str:
    """Escrita de cadastro: admin (painel/Hígia) ou care_plan:write (BFF), com anti-IDOR."""
    if _auth_disabled():
        return x_api_key or "dev_bypass_key"

    if not x_api_key or not _verify_key(x_api_key):
        raise HTTPException(
            status_code=401,
            detail="API key inválida ou ausente. Envie o header X-API-Key.",
            headers={"WWW-Authenticate": "ApiKey"},
        )

    scopes = _scopes_of(x_api_key)
    if not (scopes & _WRITE_SCOPES):
        raise HTTPException(
            status_code=403,
            detail=(
                "Acesso proibido. O escopo 'admin' ou 'care_plan:write' "
                "é necessário para esta operação."
            ),
        )

    if not _patient_allowed(x_api_key, patient_id):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Acesso proibido. A chave fornecida não tem autorização "
                f"para os dados do paciente '{patient_id}'."
            ),
        )
    _ = request
    return x_api_key


def _assert_territory_visible(patient: dict, api_key: str) -> None:
    """Fail-closed de território no detalhe de escrita: cadastro sem UBS/município
    só é mutável por admin. A allow-list já foi checada na dependência."""
    scopes = _scopes_of(api_key) if api_key and api_key != "dev_bypass_key" else {"admin"}
    if "admin" in scopes or _auth_disabled():
        return
    municipality = str(patient.get("municipality_id") or "").strip()
    ubs = str(patient.get("ubs_id") or "").strip()
    if not municipality or not ubs:
        raise HTTPException(
            status_code=403,
            detail="Acesso proibido. Território do paciente indefinido para esta operação.",
        )


@router.get("/patients")
def get_patients(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    include_archived: bool = Query(
        default=False,
        description="Quando true, inclui cadastros arquivados na lista autorizada.",
    ),
    territory: List[str] = Query(
        default=[],
        description=(
            "Escopo territorial repetível: `municipality_id` (municipal) ou "
            "`municipality_id:ubs_id` (UBS). União sem duplicar Patient."
        ),
    ),
    municipality_id: List[str] = Query(
        default=[],
        description="Atalho de escopo municipal (ou UBS se pareado com ubs_id).",
    ),
    ubs_id: List[str] = Query(
        default=[],
        description="Pareado por índice com municipality_id (ubs_id ≡ health_unit_id).",
    ),
    microarea_id: List[str] = Query(
        default=[],
        description=(
            "Pareado por índice com ubs_id (microárea dentro da UBS). Vazio = UBS inteira. "
            "Exige ubs_id no mesmo índice."
        ),
    ),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Lista o cadastro operacional. Não lê BigQuery nem gera alerta."""
    scopes = get_key_scopes(_api_key)
    is_admin = "admin" in scopes
    try:
        territories = parse_territory_scopes(
            territory=territory,
            municipality_id=municipality_id,
            ubs_id=ubs_id,
            microarea_id=microarea_id,
        )
    except InvalidTerritoryScope as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    allowed_ids, _wildcard = parse_allowed_patient_ids(
        os.getenv("ALLOWED_PATIENT_IDS", "")
    )
    if is_admin:
        allowed_ids = None
        if not territories:
            try:
                patients, total = list_patients(
                    limit=limit, offset=offset, include_archived=include_archived
                )
            except OperationalDbUnavailable as exc:
                raise _unavailable(exc) from exc
            return _list_payload(patients, total, limit, offset)

    try:
        patients, total = list_patients(
            limit=limit,
            offset=offset,
            allowed_patient_ids=allowed_ids,
            territories=territories,
            require_defined_territory=True,
            fail_closed_without_constraint=True,
            include_archived=include_archived,
        )
    except OperationalDbUnavailable as exc:
        raise _unavailable(exc) from exc
    return _list_payload(patients, total, limit, offset)


@router.get("/patients/{patient_id}")
def get_patient_by_id(
    patient_id: str,
    _api_key: str = Depends(require_patient_access("wearables:read")),
):
    """Um paciente do cadastro operacional, correlacionado por patient_id."""
    try:
        patient = get_patient(patient_id)
    except OperationalDbUnavailable as exc:
        raise _unavailable(exc) from exc
    if patient is None:
        raise HTTPException(
            status_code=404,
            detail=f"Paciente operacional '{patient_id}' não encontrado.",
        )
    return patient


def _archive_or_unarchive(
    patient_id: str,
    api_key: str,
    *,
    archive: bool,
    reason: Optional[str] = None,
) -> dict:
    try:
        patient = get_patient(patient_id)
    except OperationalDbUnavailable as exc:
        raise _unavailable(exc) from exc
    if patient is None:
        raise HTTPException(
            status_code=404,
            detail=f"Paciente operacional '{patient_id}' não encontrado.",
        )
    _assert_territory_visible(patient, api_key)
    actor = mask_api_key(api_key)
    try:
        if archive:
            return archive_patient(patient_id, archived_by=actor, reason=reason)
        return unarchive_patient(patient_id, archived_by=actor)
    except PatientNotFound as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Paciente operacional '{patient_id}' não encontrado.",
        ) from exc
    except ArchiveSchemaMissing as exc:
        raise HTTPException(
            status_code=503,
            detail="Arquivamento indisponível: aplique a migração 021_enrollments_archive.",
        ) from exc
    except ValueError as exc:
        if str(exc) == "cpf_conflict":
            raise HTTPException(
                status_code=409,
                detail="Já existe cadastro ativo com o mesmo CPF neste território.",
            ) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OperationalDbUnavailable as exc:
        raise _unavailable(exc) from exc


@router.post("/patients/{patient_id}/archive")
def archive_patient_route(
    patient_id: str,
    body: PatientArchiveIn = Body(default_factory=PatientArchiveIn),
    api_key: str = Depends(require_patient_write_access),
):
    """Arquiva o cadastro (soft-delete). Idempotente se já estiver arquivado."""
    return _archive_or_unarchive(patient_id, api_key, archive=True, reason=body.reason)


@router.post("/patients/{patient_id}/unarchive")
def unarchive_patient_route(
    patient_id: str,
    api_key: str = Depends(require_patient_write_access),
):
    """Reativa o cadastro arquivado. Idempotente se já estiver ativo."""
    return _archive_or_unarchive(patient_id, api_key, archive=False)
