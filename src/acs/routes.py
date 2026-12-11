"""Rotas /api/v1/acs/* (DRAFT). Montadas só com ACS_API_ENABLED=true.

Mesmo montadas, cada rota revalida a flag (404 se desligada) antes de qualquer
acesso a dados. Contrato: docs/contracts/acs-api-v1.yaml.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.acs import records, store
from src.acs.auth import (
    AcsPrincipal,
    actor_ref_for_subject,
    ensure_enabled,
    get_acs_principal,
)
from src.acs.store import AcsError, CommandResult

try:
    from app.security.auth import mask_api_key, require_scope
except ImportError:  # monólito
    from src.security.auth import mask_api_key, require_scope

router = APIRouter(prefix="/api/v1/acs", tags=["acs"], dependencies=[Depends(ensure_enabled)])
admin_router = APIRouter(prefix="/api/v1/admin/acs", tags=["admin", "acs"], dependencies=[Depends(ensure_enabled)])

TerritoryId = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")


def _error(exc: AcsError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"error_code": exc.code, **exc.extra})


def _command_response(result: CommandResult) -> JSONResponse:
    headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
    return JSONResponse(status_code=result.status, content=result.body, headers=headers)


def _run(principal: AcsPrincipal, key: str | None, operation: str, payload: Any, fn) -> JSONResponse:
    try:
        return _command_response(store.run_idempotent(principal, key, operation, payload, fn))
    except AcsError as exc:
        raise _error(exc) from exc


# ------------------------------------------------------------------ modelos


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


_PHONE_FORMATTING = str.maketrans("", "", " ().-\t")


def _optional_phone(value: Any) -> Any:
    """Telefone é opcional no cadastro: vazio/só espaços vira ``None``.

    Máscaras comuns (``(31) 98888-1032``) são normalizadas para dígitos; o formato
    (8–15 dígitos, ``+`` opcional) continua validado quando o campo é preenchido.
    """
    if isinstance(value, str):
        cleaned = value.strip().translate(_PHONE_FORMATTING)
        return cleaned or None
    return value


def _strip_text(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


class TerritoryOut(BaseModel):
    municipality_id: str
    ubs_id: str
    microarea_id: str


class MeOut(BaseModel):
    actor_ref: str
    role: Literal["acs"] = "acs"
    assignments: list[TerritoryOut]


class PatientCreate(Strict):
    display_name: str = Field(..., min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=20, pattern=r"^\+?[0-9]{8,15}$")
    caregiver_phone: str | None = Field(default=None, max_length=20, pattern=r"^\+?[0-9]{8,15}$")
    programs: list[str] = Field(default_factory=list, max_length=20)
    diseases: list[str] = Field(default_factory=list, max_length=30)
    isolation_social: bool = False
    municipality_id: str = TerritoryId
    ubs_id: str = TerritoryId
    microarea_id: str = TerritoryId

    # Cadastro mínimo: só o nome e o território (validado contra a lotação do ACS)
    # são obrigatórios. Demais campos cadastrais são opcionais (ausente/null/"").
    @field_validator("phone", "caregiver_phone", mode="before")
    @classmethod
    def _normalize_phone(cls, value: Any) -> Any:
        return _optional_phone(value)

    @field_validator("display_name", mode="before")
    @classmethod
    def _strip_name(cls, value: Any) -> Any:
        return _strip_text(value)


class PatientPatch(Strict):
    display_name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=20, pattern=r"^\+?[0-9]{8,15}$")
    caregiver_phone: str | None = Field(default=None, max_length=20, pattern=r"^\+?[0-9]{8,15}$")
    programs: list[str] | None = Field(default=None, max_length=20)
    diseases: list[str] | None = Field(default=None, max_length=30)
    isolation_social: bool | None = None
    municipality_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    ubs_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    microarea_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")

    # PATCH: telefone vazio limpa o campo (None); nome continua exigindo 2+ caracteres.
    @field_validator("phone", "caregiver_phone", mode="before")
    @classmethod
    def _normalize_phone(cls, value: Any) -> Any:
        return _optional_phone(value)

    @field_validator("display_name", mode="before")
    @classmethod
    def _strip_name(cls, value: Any) -> Any:
        return _strip_text(value)


class VisitCreate(Strict):
    patient_id: str = Field(..., min_length=3, max_length=64)
    scheduled_for: date
    kind: Literal["ROUTINE", "FOLLOW_UP", "DEVICE_INSTALLATION", "POST_DISCHARGE"] = "ROUTINE"


class VisitReport(Strict):
    """Relatório mínimo. Texto livre limitado; sem campos de sinais vitais (vêm do relógio)."""

    observed_at: str | None = Field(default=None, max_length=40)
    notes: str | None = Field(default=None, max_length=2000)
    checklist: dict[str, bool] = Field(default_factory=dict, max_length=40)
    medication_adherence: Literal["ADHERENT", "PARTIAL", "NOT_ADHERENT", "UNKNOWN"] | None = None
    referral_needed: bool = False


class VisitComplete(Strict):
    outcome: Literal["COMPLETED", "PATIENT_ABSENT", "REFUSED", "RESCHEDULE_REQUESTED"]
    report: VisitReport = Field(default_factory=VisitReport)


class InstallationCreate(Strict):
    patient_id: str = Field(..., min_length=3, max_length=64)
    device_id: str = Field(..., min_length=1, max_length=128)
    visit_id: str | None = Field(default=None, min_length=3, max_length=64)


class HospitalizationStart(Strict):
    patient_id: str = Field(..., min_length=3, max_length=64)
    hospital_label: str = Field(..., min_length=1, max_length=160)
    unit_label: str | None = Field(default=None, max_length=120)
    admission_reason: str | None = Field(default=None, max_length=2000)
    diagnoses: str | None = Field(default=None, max_length=2000)


class HospitalizationDischarge(Strict):
    """Sem score/risco do cliente: avaliação oficial é do backend (não implementada aqui)."""

    current_state: str | None = Field(default=None, max_length=2000)
    symptoms: str | None = Field(default=None, max_length=2000)
    ac_classification: str | None = Field(default=None, max_length=60)
    medication_update_notes: str | None = Field(default=None, max_length=2000)


ProfessionalRole = Literal["Médico", "ACS", "Enfermeiro", "Técnico de enfermagem", "Recepcionista", "Dentista", "Outro"]
EmploymentType = Literal["Efetivo", "Contratado", "Temporário", "Terceirizado", "Residente", "Outro"]


class ProfessionalCreate(Strict):
    """Vínculo informativo da equipe da UBS. Não cria conta, papel, convite nem lotação."""

    display_name: str = Field(..., min_length=2, max_length=120)
    cpf: str = Field(..., min_length=11, max_length=14, pattern=r"^[0-9.\-\s]{11,14}$")
    mother_name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=8, max_length=20, pattern=r"^[+0-9\s().-]{8,20}$")
    role: ProfessionalRole
    employment: EmploymentType
    cnes: str = Field(..., min_length=1, max_length=15, pattern=r"^[0-9]+$")
    ine: str = Field(..., min_length=1, max_length=15, pattern=r"^[0-9]+$")
    municipality_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    ubs_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")


class ProfessionalPatch(Strict):
    display_name: str | None = Field(default=None, min_length=2, max_length=120)
    mother_name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, min_length=8, max_length=20, pattern=r"^[+0-9\s().-]{8,20}$")
    role: ProfessionalRole | None = None
    employment: EmploymentType | None = None
    cnes: str | None = Field(default=None, min_length=1, max_length=15, pattern=r"^[0-9]+$")
    ine: str | None = Field(default=None, min_length=1, max_length=15, pattern=r"^[0-9]+$")


class AssignmentsSet(Strict):
    auth0_sub: str = Field(..., min_length=3, max_length=200)
    assignments: list[TerritoryOut] = Field(..., max_length=50)


# ------------------------------------------------------------------ identidade


@router.get("/me", response_model=MeOut)
def acs_me(principal: AcsPrincipal = Depends(get_acs_principal)):
    return MeOut(
        actor_ref=principal.actor_ref,
        assignments=[TerritoryOut(**t.__dict__) for t in principal.assignments],
    )


# ------------------------------------------------------------------ pacientes


@router.get("/patients")
def acs_list_patients(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    try:
        items, total = store.list_patients(principal, limit, offset)
    except AcsError as exc:
        raise _error(exc) from exc
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/patients/{patient_id}")
def acs_get_patient(patient_id: str, response: Response, principal: AcsPrincipal = Depends(get_acs_principal)):
    try:
        patient = store.get_patient(principal, patient_id)
    except AcsError as exc:
        raise _error(exc) from exc
    response.headers["ETag"] = f'"{patient["registry_version"]}"'
    return patient


@router.post("/patients", status_code=201)
def acs_create_patient(
    body: PatientCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    data = body.model_dump()
    return _run(principal, idempotency_key, "patient.create", data,
                lambda conn: (201, store.create_patient(conn, principal, data)))


def _parse_if_match(value: str | None) -> int:
    raw = (value or "").strip().removeprefix("W/").strip('"')
    if not raw.isdigit() or int(raw) < 1:
        raise HTTPException(status_code=428, detail={"error_code": "ACS_IF_MATCH_REQUIRED"})
    return int(raw)


@router.patch("/patients/{patient_id}")
def acs_update_patient(
    patient_id: str,
    body: PatientPatch,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    expected = _parse_if_match(if_match)
    changes = body.model_dump(exclude_unset=True)
    return _run(principal, idempotency_key, "patient.update", {"patient_id": patient_id, "expected": expected, "changes": changes},
                lambda conn: (200, store.update_patient(conn, principal, patient_id, expected, changes)))


# ------------------------------------------------------------------ agenda e visitas


@router.get("/agenda")
def acs_agenda(
    date_from: date | None = Query(default=None, alias="from"),
    date_to: date | None = Query(default=None, alias="to"),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    start = date_from or date.today()
    end = date_to or (start + timedelta(days=7))
    if end < start or (end - start).days > 62:
        raise HTTPException(status_code=400, detail={"error_code": "ACS_AGENDA_RANGE_INVALID"})
    try:
        items, total = store.list_agenda(principal, start, end, limit, offset)
    except AcsError as exc:
        raise _error(exc) from exc
    return {"items": items, "total": total, "limit": limit, "offset": offset, "from": start.isoformat(), "to": end.isoformat()}


@router.post("/visits", status_code=201)
def acs_create_visit(
    body: VisitCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    data = body.model_dump(mode="json")
    return _run(principal, idempotency_key, "visit.create", data,
                lambda conn: (201, store.create_visit(conn, principal, body.patient_id, body.scheduled_for, body.kind)))


@router.post("/visits/{visit_id}/start")
def acs_start_visit(
    visit_id: str,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    return _run(principal, idempotency_key, "visit.start", {"visit_id": visit_id},
                lambda conn: (200, store.start_visit(conn, principal, visit_id)))


@router.post("/visits/{visit_id}/complete")
def acs_complete_visit(
    visit_id: str,
    body: VisitComplete,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    data = body.model_dump(mode="json")
    return _run(principal, idempotency_key, "visit.complete", {"visit_id": visit_id, **data},
                lambda conn: (200, store.complete_visit(conn, principal, visit_id, body.outcome, data["report"])))


# ------------------------------------------------------------------ instalação do VE30


@router.post("/device-installations", status_code=201)
def acs_install_device(
    body: InstallationCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    data = body.model_dump()
    return _run(principal, idempotency_key, "device.install", data,
                lambda conn: (201, store.create_installation(conn, principal, body.patient_id, body.device_id, body.visit_id)))


@router.get("/device-installations/{installation_id}")
def acs_installation_status(installation_id: str, principal: AcsPrincipal = Depends(get_acs_principal)):
    try:
        return store.get_installation(principal, installation_id)
    except AcsError as exc:
        raise _error(exc) from exc


# ------------------------------------------------------------------ internação e alta


@router.get("/hospitalizations")
def acs_list_hospitalizations(
    patient_id: str | None = Query(default=None, min_length=3, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    try:
        items, total = records.list_hospitalizations(principal, patient_id, limit, offset)
    except AcsError as exc:
        raise _error(exc) from exc
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post("/hospitalizations", status_code=201)
def acs_start_hospitalization(
    body: HospitalizationStart,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    data = body.model_dump()
    return _run(principal, idempotency_key, "hospitalization.start", data,
                lambda conn: (201, records.start_hospitalization(conn, principal, data)))


@router.post("/hospitalizations/{hospitalization_id}/discharge")
def acs_discharge_hospitalization(
    hospitalization_id: str,
    body: HospitalizationDischarge,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    data = body.model_dump()
    return _run(principal, idempotency_key, "hospitalization.discharge", {"hospitalization_id": hospitalization_id, **data},
                lambda conn: (200, records.discharge_hospitalization(conn, principal, hospitalization_id, data)))


# ------------------------------------------------------------------ profissionais (vínculo informativo)


@router.get("/professionals")
def acs_list_professionals(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    try:
        items, total = records.list_professionals(principal, limit, offset)
    except AcsError as exc:
        raise _error(exc) from exc
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post("/professionals", status_code=201)
def acs_create_professional(
    body: ProfessionalCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    data = body.model_dump()
    return _run(principal, idempotency_key, "professional.create", data,
                lambda conn: (201, records.create_professional(conn, principal, data)))


@router.patch("/professionals/{professional_id}")
def acs_update_professional(
    professional_id: str,
    body: ProfessionalPatch,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    expected = _parse_if_match(if_match)
    changes = body.model_dump(exclude_unset=True)
    return _run(principal, idempotency_key, "professional.update",
                {"professional_id": professional_id, "expected": expected, "changes": changes},
                lambda conn: (200, records.update_professional(conn, principal, professional_id, expected, changes)))


# ------------------------------------------------------------------ admin: lotação


@admin_router.put("/assignments")
def admin_set_acs_assignments(body: AssignmentsSet, api_key: str = Depends(require_scope("admin"))):
    actor_ref = actor_ref_for_subject(body.auth0_sub.strip())
    try:
        saved = store.set_assignments(actor_ref, [a.model_dump() for a in body.assignments], f"admin:{mask_api_key(api_key)}")
    except AcsError as exc:
        raise _error(exc) from exc
    return {"actor_ref": actor_ref, "assignments": [t.__dict__ for t in saved]}


def include_acs_routes(application) -> bool:
    """Monta as rotas só com a flag ligada. Devolve True se montou."""
    from src.acs.config import acs_enabled

    if not acs_enabled():
        return False
    application.include_router(router)
    application.include_router(admin_router)
    return True
