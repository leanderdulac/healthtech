"""Rotas /api/v1/acs/* (DRAFT). Montadas só com ACS_API_ENABLED=true.

Mesmo montadas, cada rota revalida a flag (404 se desligada) antes de qualquer
acesso a dados. Contrato: docs/contracts/acs-api-v1.yaml.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.acs import consents, records, store
from src.acs.auth import (
    AcsPrincipal,
    actor_ref_for_subject,
    ensure_enabled,
    get_acs_or_clinic_principal,
    get_acs_principal,
)
from src.acs.phone import PHONE_INVALID_MESSAGE, canonicalize_stored_phone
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


def _after_whatsapp_commit(principal: AcsPrincipal, patient: dict[str, Any], data: Any) -> None:
    """Roda depois do commit do cadastro: SQLite/Postgres não aceitam outra escrita na mesma transação."""
    try:
        from app.services.whatsapp_enrollment import after_acs_write

        after_acs_write(patient, data if isinstance(data, dict) else {}, principal.actor_ref)
    except Exception:
        pass


def _assert_clinic_patient_access(request_api_key: str | None, patient_id: str, principal: AcsPrincipal) -> None:
    if not principal.clinic_wide:
        return
    try:
        from app.security.auth import check_patient_authorization
    except ImportError:
        from src.security.auth import check_patient_authorization

    if request_api_key and not check_patient_authorization(request_api_key, patient_id):
        raise HTTPException(
            status_code=403,
            detail={
                "error_code": "ACS_PATIENT_FORBIDDEN",
                "message": "A chave da enfermagem não tem autorização para este paciente.",
            },
        )


def _assert_opt_in_phones(data: dict[str, Any], existing: dict[str, Any] | None = None) -> None:
    opt_in = data.get("whatsapp_reminders_opt_in")
    if not isinstance(opt_in, dict) or not opt_in.get("granted"):
        return
    from src.acs.phone import phone_issue, to_e164_br

    role = str(opt_in.get("recipient_role") or "").strip().upper() or None
    patient_phone = data["phone"] if "phone" in data else (existing or {}).get("phone")
    caregiver_phone = data["caregiver_phone"] if "caregiver_phone" in data else (existing or {}).get("caregiver_phone")
    problems: list[str] = []
    if role in ("PATIENT", "BOTH") and not to_e164_br(patient_phone):
        if phone_issue(patient_phone) == "invalid":
            problems.append("Telefone do paciente inválido para consentimento WhatsApp.")
        else:
            problems.append("Telefone do paciente ausente: o consentimento WhatsApp do paciente não pode ser gravado.")
    if role in ("CAREGIVER", "BOTH") and not to_e164_br(caregiver_phone):
        if phone_issue(caregiver_phone) == "invalid":
            problems.append("Telefone do cuidador inválido para consentimento WhatsApp.")
        else:
            problems.append("Telefone do cuidador ausente: o consentimento WhatsApp do cuidador não pode ser gravado.")
    if role is None and not to_e164_br(patient_phone) and not to_e164_br(caregiver_phone):
        if phone_issue(patient_phone) == "invalid" or phone_issue(caregiver_phone) == "invalid":
            problems.append("Telefone inválido para consentimento WhatsApp.")
        else:
            problems.append("Nenhum telefone válido para gravar o consentimento WhatsApp.")
    if problems:
        raise HTTPException(
            status_code=422,
            detail={"error_code": "ACS_WHATSAPP_PHONE_INVALID", "message": " ".join(problems), "reasons": problems},
        )


# ------------------------------------------------------------------ modelos


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


_PHONE_FORMATTING = str.maketrans("", "", " ().-\t")


def _optional_phone(value: Any) -> Any:
    """Telefone é opcional no cadastro: vazio/só espaços vira ``None``.

    Máscaras comuns (``(31) 98888-1032``), 0 no DDD e prefixo 55/+55 são
    normalizados. Número preenchido e inválido falha com mensagem clara.
    """
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip().translate(_PHONE_FORMATTING)
        if not cleaned:
            return None
        value = cleaned
    try:
        return canonicalize_stored_phone(str(value) if value is not None else None)
    except ValueError as exc:
        raise ValueError(str(exc) or PHONE_INVALID_MESSAGE) from exc


def _strip_text(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def cpf_is_valid(digits: str) -> bool:
    """CPF com 11 dígitos e os 2 dígitos verificadores corretos (rejeita sequências repetidas)."""
    if len(digits) != 11 or not digits.isdigit() or digits == digits[0] * 11:
        return False
    for size in (9, 10):
        total = sum(int(d) * w for d, w in zip(digits[:size], range(size + 1, 1, -1)))
        check = (total * 10) % 11 % 10
        if check != int(digits[size]):
            return False
    return True


def _normalize_cpf(value: Any) -> Any:
    value = _blank_to_none(value)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("CPF deve ser texto")
    digits = value.translate(str.maketrans("", "", " .-/"))
    if not cpf_is_valid(digits):
        # Mensagem sem ecoar o valor.
        raise ValueError("CPF inválido (11 dígitos com dígito verificador correto)")
    return digits


def _check_birth_date(value: date | None) -> date | None:
    if value is None:
        return None
    if value > date.today() or value.year < 1900:
        raise ValueError("Data de nascimento fora do intervalo aceito")
    return value


SexValue = Literal["FEMALE", "MALE", "INTERSEX", "NOT_INFORMED"]
FunctionalStatusValue = Literal["INDEPENDENT", "PARTIALLY_DEPENDENT", "DEPENDENT_NOT_BEDRIDDEN", "BEDRIDDEN"]


class RegistryFields(BaseModel):
    """Campos cadastrais opcionais (dado pessoal; cifrados no banco; nunca em log). Sem CNS: só CPF."""

    cpf: str | None = Field(default=None, max_length=20)
    mother_name: str | None = Field(default=None, min_length=2, max_length=120)
    birth_date: date | None = None
    sex: SexValue | None = None
    address: str | None = Field(default=None, max_length=300)
    record_number: str | None = Field(default=None, max_length=40)
    functional_status: FunctionalStatusValue | None = None

    @field_validator("cpf", mode="before")
    @classmethod
    def _v_cpf(cls, value: Any) -> Any:
        return _normalize_cpf(value)

    @field_validator("mother_name", "address", "record_number", "sex", "functional_status", "birth_date", mode="before")
    @classmethod
    def _v_blank(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("birth_date")
    @classmethod
    def _v_birth(cls, value: date | None) -> date | None:
        return _check_birth_date(value)


class MedicationItem(Strict):
    """Medicamento do cadastro do ACS (mesmo formato do formulário do app: nome + posologia).

    Campos de lembrete são opcionais: clientes 1.1.6/1.1.7 que enviam só name/dosage
    continuam válidos.
    """

    name: str = Field(default="", max_length=200)
    dosage: str = Field(default="", max_length=200)
    times: list[str] | None = Field(default=None, max_length=6)
    days_of_week: list[int] | None = Field(default=None, max_length=7)
    as_needed: bool | None = None

    @field_validator("name", "dosage", mode="before")
    @classmethod
    def _v_text(cls, value: Any) -> Any:
        if value is None:
            return ""
        return value.strip() if isinstance(value, str) else value

    @field_validator("times")
    @classmethod
    def _v_times(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        from src.acs.medication_schedule import normalize_hhmm, send_window

        start, end = send_window()
        out: list[str] = []
        for item in value:
            hhmm = normalize_hhmm(item)
            if not hhmm:
                raise ValueError("times deve usar HH:MM")
            if not (start <= hhmm <= end):
                raise ValueError("times fora da janela de envio")
            if hhmm not in out:
                out.append(hhmm)
        return out

    @field_validator("days_of_week")
    @classmethod
    def _v_days(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        from src.acs.medication_schedule import normalize_days

        return normalize_days(value)


class WhatsappRemindersOptIn(Strict):
    """Aceite explícito de lembretes WhatsApp no cadastro. Sem este granted=true nada é enviado."""

    granted: bool
    recipient_role: Literal["PATIENT", "CAREGIVER", "BOTH"] | None = None
    evidence: str | None = Field(default=None, max_length=300)


class RiskInput(Strict):
    """Fatos estruturados da avaliação de risco (Onda 2). Todos obrigatórios; sem coerção.

    Score, faixa e elegibilidade calculados no tablet NÃO são aceitos (extra="forbid" no paciente).
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    active_disease_count: int = Field(..., ge=0, le=2**53 - 1)
    cognitive_disorder: bool
    mental_disorder: bool
    heart_failure: bool
    hepatic_failure: bool
    active_neoplasm: bool
    neoplasm_under_treatment: bool
    copd: bool
    chronic_kidney_disease: bool
    uncontrolled_diabetes: bool
    coronary_artery_disease: bool
    reduced_mobility: bool
    continuous_medication_count: int = Field(..., ge=0, le=2**53 - 1)
    hospitalization_last_6_months: bool
    social_isolation: bool
    lives_alone: bool
    no_capable_caregiver: bool


class RiskInputField(BaseModel):
    """risk_input opcional (clientes antigos não enviam). null = não informado, nada é recalculado."""

    risk_input: RiskInput | None = None


class CaregiverMedicationsFields(BaseModel):
    """Nome do cuidador/responsável e medicamentos do cadastro (Onda 1, migração 018).

    Opcionais: clientes antigos (ACS 1.1.6) não enviam e continuam funcionando.
    Dado pessoal/clínico: cifrado no banco; nunca em log.
    """

    caregiver_name: str | None = Field(default=None, max_length=120)
    medications: list[MedicationItem] | None = Field(default=None, max_length=30)
    whatsapp_reminders_opt_in: WhatsappRemindersOptIn | None = None

    @field_validator("caregiver_name", mode="before")
    @classmethod
    def _v_caregiver(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("medications")
    @classmethod
    def _v_medications(cls, value: Any) -> Any:
        if value is None:
            return None
        # Linhas totalmente em branco (formulário vazio) não viram medicamento.
        return [m for m in value if m.name or m.dosage]


class TerritoryOut(BaseModel):
    municipality_id: str
    ubs_id: str
    microarea_id: str


class MeOut(BaseModel):
    actor_ref: str
    role: Literal["acs"] = "acs"
    assignments: list[TerritoryOut]


class PatientCreate(RegistryFields, CaregiverMedicationsFields, RiskInputField, Strict):
    display_name: str = Field(..., min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=20)
    caregiver_phone: str | None = Field(default=None, max_length=20)
    programs: list[str] = Field(default_factory=list, max_length=20)
    diseases: list[str] = Field(default_factory=list, max_length=30)
    isolation_social: bool = False
    municipality_id: str = TerritoryId
    ubs_id: str = TerritoryId
    microarea_id: str = TerritoryId
    device_id: str | None = None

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

    @field_validator("device_id", mode="before")
    @classmethod
    def _v_device(cls, value: Any) -> Any:
        return _blank_to_none(value)


class PatientPatch(RegistryFields, CaregiverMedicationsFields, RiskInputField, Strict):
    display_name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=20)
    caregiver_phone: str | None = Field(default=None, max_length=20)
    programs: list[str] | None = Field(default=None, max_length=20)
    diseases: list[str] | None = Field(default=None, max_length=30)
    isolation_social: bool | None = None
    municipality_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    ubs_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    microarea_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    device_id: str | None = None

    # PATCH: telefone vazio limpa o campo (None); nome continua exigindo 2+ caracteres.
    @field_validator("phone", "caregiver_phone", mode="before")
    @classmethod
    def _normalize_phone(cls, value: Any) -> Any:
        return _optional_phone(value)

    @field_validator("display_name", mode="before")
    @classmethod
    def _strip_name(cls, value: Any) -> Any:
        return _strip_text(value)

    @field_validator("device_id", mode="before")
    @classmethod
    def _v_device(cls, value: Any) -> Any:
        return _blank_to_none(value)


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


class LinkCodeCreate(Strict):
    ttl_hours: int | None = None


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
def acs_get_patient(
    patient_id: str,
    response: Response,
    request: Request,
    principal: AcsPrincipal = Depends(get_acs_or_clinic_principal),
):
    _assert_clinic_patient_access(request.headers.get("x-api-key"), patient_id, principal)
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
    data = body.model_dump(mode="json")
    _assert_opt_in_phones(data)
    response = _run(principal, idempotency_key, "patient.create", data,
                    lambda conn: (201, store.create_patient(conn, principal, data)))
    try:
        import json as _json

        _after_whatsapp_commit(principal, _json.loads(response.body), data)
    except Exception:
        pass
    return response


def _parse_if_match(value: str | None) -> int:
    raw = (value or "").strip().removeprefix("W/").strip('"')
    if not raw.isdigit() or int(raw) < 1:
        raise HTTPException(status_code=428, detail={"error_code": "ACS_IF_MATCH_REQUIRED"})
    return int(raw)


@router.patch("/patients/{patient_id}")
def acs_update_patient(
    patient_id: str,
    body: PatientPatch,
    request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_or_clinic_principal),
):
    _assert_clinic_patient_access(request.headers.get("x-api-key"), patient_id, principal)
    expected = _parse_if_match(if_match)
    changes = body.model_dump(exclude_unset=True, mode="json")
    try:
        existing = store.get_patient(principal, patient_id)
    except AcsError as exc:
        raise _error(exc) from exc
    merged = {**existing, **changes}
    if "whatsapp_reminders_opt_in" not in changes:
        merged["whatsapp_reminders_opt_in"] = existing.get("whatsapp_reminders_opt_in")
    _assert_opt_in_phones(merged, existing)
    response = _run(principal, idempotency_key, "patient.update", {"patient_id": patient_id, "expected": expected, "changes": changes},
                    lambda conn: (200, store.update_patient(conn, principal, patient_id, expected, changes)))
    try:
        import json as _json

        _after_whatsapp_commit(principal, _json.loads(response.body), changes)
    except Exception:
        pass
    return response


@router.post("/patients/{patient_id}/link-code", status_code=201)
def acs_create_link_code(
    patient_id: str,
    body: LinkCodeCreate | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    payload = {"patient_id": patient_id, "ttl_hours": None if body is None else body.ttl_hours}
    return _run(
        principal,
        idempotency_key,
        "patient.link_code",
        payload,
        lambda conn: (201, store.issue_link_code(principal, patient_id, payload["ttl_hours"], conn)),
    )


# ------------------------------------------------------------------ termo de consentimento (LGPD)


class ConsentUpload(Strict):
    term_version: str = Field(..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    image_data_uri: str = Field(..., min_length=32, max_length=4_300_000)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    captured_at: datetime | None = None


class ConsentRevoke(Strict):
    reason: str | None = Field(default=None, max_length=500)


@router.post("/patients/{patient_id}/consents", status_code=201)
def acs_upload_consent(
    patient_id: str,
    body: ConsentUpload,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    try:
        result = consents.create_consent(principal, idempotency_key, patient_id, body.term_version, body.image_data_uri,
                                         body.sha256, body.captured_at)
    except AcsError as exc:
        raise _error(exc) from exc
    return _command_response(result)


@router.get("/patients/{patient_id}/consents")
def acs_list_consents(patient_id: str, principal: AcsPrincipal = Depends(get_acs_principal)):
    try:
        items = consents.list_consents(principal, patient_id)
    except AcsError as exc:
        raise _error(exc) from exc
    return {"items": items}


@router.post("/patients/{patient_id}/consents/{consent_id}/revoke")
def acs_revoke_consent(
    patient_id: str,
    consent_id: str,
    body: ConsentRevoke,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AcsPrincipal = Depends(get_acs_principal),
):
    try:
        result = consents.revoke_consent(principal, idempotency_key, patient_id, consent_id, _blank_to_none(body.reason))
    except AcsError as exc:
        raise _error(exc) from exc
    return _command_response(result)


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


# ------------------------------------------------------------------ admin: termo de consentimento


@admin_router.get("/consents/{consent_id}/signed-url")
def admin_consent_signed_url(consent_id: str, response: Response, api_key: str = Depends(require_scope("admin"))):
    try:
        out = consents.admin_signed_url(consent_id, f"admin:{mask_api_key(api_key)}")
    except AcsError as exc:
        raise _error(exc) from exc
    response.headers["Cache-Control"] = "no-store"
    return out


@admin_router.post("/consents/{consent_id}/revoke")
def admin_consent_revoke(consent_id: str, body: ConsentRevoke, api_key: str = Depends(require_scope("admin"))):
    try:
        return consents.admin_revoke(consent_id, f"admin:{mask_api_key(api_key)}", _blank_to_none(body.reason))
    except AcsError as exc:
        raise _error(exc) from exc


def include_acs_routes(application) -> bool:
    """Monta as rotas só com a flag ligada. Devolve True se montou."""
    from src.acs.config import acs_enabled

    if not acs_enabled():
        return False
    application.include_router(router)
    application.include_router(admin_router)
    return True
