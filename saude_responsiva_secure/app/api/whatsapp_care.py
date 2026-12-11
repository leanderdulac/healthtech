"""Rotas do canal WhatsApp de plano de cuidado e lembretes de medicação.

Três públicos, três escopos (nenhum herda do outro):
- Web/BFF (``care_plan:write``): plano, itens, medicação, seleção, consentimento,
  agendas, prévia, log de envios e fila de revisão da enfermeira.
- SM Click (``whatsapp:care_plan``): busca devidos, reporta recibo e relato.
- Admin (``admin``): status e ciclo push (dry-run por padrão).

A chave ``SMCLICK_READ_API_KEY`` (wearables:read) não acessa nada daqui.
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.security.auth import (
    CARE_PLAN_WRITE_SCOPE,
    WHATSAPP_CARE_PLAN_SCOPE,
    check_patient_authorization,
    get_key_scopes,
    mask_api_key,
    require_scope,
)
from app.services import whatsapp_care as care
from app.services import whatsapp_care_smclick as push

router = APIRouter(prefix="/api/v1/whatsapp-care", tags=["whatsapp-care"])


def _call(fn: Callable, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except care.CareValidationError as exc:
        detail: Any = str(exc)
        if exc.reasons:
            detail = {"message": str(exc), "blocked_reasons": exc.reasons}
        raise HTTPException(status_code=422, detail=detail) from exc
    except care.CareConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except care.CareNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except push.FeatureDisabled as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except care.CareStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _patient_filter(api_key: str, settings: Settings) -> Optional[Callable[[str], bool]]:
    if "admin" in get_key_scopes(api_key, settings):
        return None
    return lambda pid: check_patient_authorization(api_key, pid, settings)


# ------------------------------------------------------------------ modelos


class PlanIn(BaseModel):
    patient_id: str = Field(..., max_length=128)
    origin: str
    status: str
    hospitalization_id: Optional[str] = Field(default=None, max_length=128)
    transition_id: Optional[str] = Field(default=None, max_length=128)
    plan_version: int = Field(default=1, ge=1)
    responsible_professional_id: str = Field(..., max_length=128)
    timezone: str = "America/Sao_Paulo"


class ItemIn(BaseModel):
    care_type: str
    status: str
    catalog_ref: Optional[str] = Field(default=None, max_length=64)
    patient_content: Optional[str] = Field(default=None, max_length=300)
    content_approved_by: Optional[str] = Field(default=None, max_length=128)
    official_event_id: Optional[str] = Field(default=None, max_length=128)
    event_confirmed_at: Optional[str] = None
    event_when_text: Optional[str] = Field(default=None, max_length=200)
    # Data/hora exata do evento (ISO 8601 com fuso). Só gravada com a migração 015 aplicada.
    event_scheduled_at: Optional[str] = None


class MedicationIn(BaseModel):
    official_orientation_ref: str = Field(..., max_length=128)
    instruction_text: Optional[str] = Field(default=None, max_length=200)
    as_needed: bool = False
    source: str = Field(..., max_length=64)
    reconciled_by: Optional[str] = Field(default=None, max_length=128)
    reconciled_at: Optional[str] = None
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    status: str


class SelectionIn(BaseModel):
    patient_id: str = Field(..., max_length=128)
    priority: str = "STANDARD"
    hospitalization_id: Optional[str] = Field(default=None, max_length=128)
    transition_id: Optional[str] = Field(default=None, max_length=128)
    selected_by: str = Field(..., max_length=128)


class ConsentIn(BaseModel):
    patient_id: str = Field(..., max_length=128)
    recipient_role: str
    recipient_phone_e164: str = Field(..., max_length=20)
    authorized_patient_name: Optional[str] = Field(default=None, max_length=120)
    content_scopes: List[str]
    consent_evidence: str = Field(..., max_length=300)
    identity_verified_by: str = Field(..., max_length=128)
    identity_verification_method: str = Field(..., max_length=200)


class RevokeIn(BaseModel):
    reason: str = Field(..., min_length=3, max_length=200)


class ScheduleIn(BaseModel):
    patient_id: str = Field(..., max_length=128)
    care_plan_id: str = Field(..., max_length=128)
    target_kind: str
    target_id: str = Field(..., max_length=128)
    local_times: List[str]
    days_of_week: Optional[List[int]] = None
    timezone: Optional[str] = None
    valid_from: str
    valid_until: Optional[str] = None
    created_by: str = Field(..., max_length=128)


class StatusIn(BaseModel):
    status: str
    provider_event_id: str = Field(..., max_length=128)
    occurred_at: Optional[str] = None
    provider_message_id: Optional[str] = Field(default=None, max_length=128)
    error_code: Optional[str] = Field(default=None, max_length=64)


class ReportIn(BaseModel):
    dispatch_id: str = Field(..., max_length=128)
    provider_event_id: str = Field(..., max_length=128)
    report_code: Optional[str] = None
    # Palavra digitada pelo paciente só para opt-out (SAIR/PARAR/STOP). Não é gravada.
    keyword: Optional[str] = Field(default=None, max_length=32)
    declared_respondent_role: Optional[str] = None
    occurred_at: Optional[str] = None


class ResolveIn(BaseModel):
    resolved_by: str = Field(..., max_length=128)
    resolution_code: str = Field(..., min_length=3, max_length=64)
    resume_routine: bool = False


class RequeueIn(BaseModel):
    requested_by: str = Field(..., max_length=128)


# ------------------------------------------------------------------ Web / BFF

_write = Depends(require_scope(CARE_PLAN_WRITE_SCOPE))


@router.put("/plans/{care_plan_id}")
def put_plan(care_plan_id: str, body: PlanIn, api_key: str = _write):
    data = body.model_dump()
    data["care_plan_id"] = care_plan_id
    return {"ok": True, "plan": _call(care.upsert_plan, data, mask_api_key(api_key))}


@router.put("/plans/{care_plan_id}/items/{care_plan_item_id}")
def put_item(care_plan_id: str, care_plan_item_id: str, body: ItemIn, api_key: str = _write):
    return {"ok": True, "item": _call(care.upsert_item, care_plan_id, care_plan_item_id, body.model_dump(), mask_api_key(api_key))}


@router.put("/plans/{care_plan_id}/medications/{medication_entry_id}")
def put_medication(care_plan_id: str, medication_entry_id: str, body: MedicationIn, api_key: str = _write):
    return {
        "ok": True,
        "medication": _call(
            care.upsert_medication, care_plan_id, medication_entry_id, body.model_dump(), mask_api_key(api_key)
        ),
    }


@router.post("/selections", status_code=201)
def post_selection(body: SelectionIn, api_key: str = _write):
    return {"ok": True, "selection": _call(care.select_patient, body.model_dump(), mask_api_key(api_key))}


@router.post("/selections/{selection_id}/end")
def end_selection(selection_id: str, api_key: str = _write):
    return {"ok": True, "selection": _call(care.end_selection, selection_id, mask_api_key(api_key))}


@router.post("/consents", status_code=201)
def post_consent(body: ConsentIn, api_key: str = _write):
    return {"ok": True, "consent": _call(care.grant_consent, body.model_dump(), mask_api_key(api_key))}


@router.post("/consents/{consent_id}/revoke")
def revoke_consent(consent_id: str, body: RevokeIn, api_key: str = _write):
    return {"ok": True, "consent": _call(care.revoke_consent, consent_id, body.reason, mask_api_key(api_key))}


@router.post("/schedules", status_code=201)
def post_schedule(body: ScheduleIn, api_key: str = _write):
    return {"ok": True, "schedule": _call(care.create_schedule, body.model_dump(), mask_api_key(api_key))}


@router.post("/schedules/{schedule_id}/{action}")
def schedule_action(schedule_id: str, action: str, api_key: str = _write):
    target = {"pause": "PAUSED", "resume": "ACTIVE", "cancel": "CANCELLED"}.get(action)
    if not target:
        raise HTTPException(status_code=404, detail="Ação desconhecida (pause, resume, cancel).")
    return {"ok": True, "schedule": _call(care.set_schedule_status, schedule_id, target, mask_api_key(api_key))}


@router.get("/patients/{patient_id}/preview")
def patient_preview(patient_id: str, _api_key: str = _write):
    return {"ok": True, "preview": _call(care.preview_patient, patient_id)}


@router.get("/patients/{patient_id}/dispatches")
def patient_dispatches(patient_id: str, _api_key: str = _write):
    return {"ok": True, "dispatches": _call(care.list_dispatches, patient_id)}


@router.post("/dispatches/{dispatch_id}/requeue")
def requeue(dispatch_id: str, body: RequeueIn, _api_key: str = _write):
    return {"ok": True, "dispatch": _call(care.requeue_dispatch, dispatch_id, body.requested_by)}


@router.get("/review-items")
def review_items(
    status_filter: str = Query("OPEN", alias="status"),
    patient_id: Optional[str] = None,
    _api_key: str = _write,
):
    return {"ok": True, "items": _call(care.list_review_items, status_filter, patient_id)}


@router.post("/review-items/{review_id}/resolve")
def resolve_review(review_id: str, body: ResolveIn, _api_key: str = _write):
    return {"ok": True, "review": _call(care.resolve_review_item, review_id, body.model_dump())}


# ------------------------------------------------------------------ SM Click

_smclick = Depends(require_scope(WHATSAPP_CARE_PLAN_SCOPE))


@router.get("/due")
def due(
    limit: int = Query(50, ge=1, le=200),
    claim: bool = True,
    api_key: str = _smclick,
    settings: Settings = Depends(get_settings),
):
    reason = push.gate_reason(settings, require_mode="pull")
    if reason:
        raise HTTPException(status_code=503, detail=reason)
    dry_run = bool(settings.whatsapp_care_plan_dry_run)
    items = _call(
        care.collect_due,
        claim=claim,
        dry_run=dry_run,
        limit=limit,
        patient_filter=_patient_filter(api_key, settings),
    )
    return {"ok": True, "dry_run": dry_run, "items": items, "template_version": care.TEMPLATE_VERSION}


class ScopedDueIn(BaseModel):
    patient_ids: List[str] = Field(min_length=1, max_length=50)
    limit: int = Field(default=50, ge=1, le=200)
    claim: bool = True


@router.post("/due/scoped")
def due_scoped(
    body: ScopedDueIn,
    api_key: str = _smclick,
    settings: Settings = Depends(get_settings),
):
    """Homologação com pacientes explícitos; não altera os demais envios da fila."""
    reason = push.gate_reason(settings, require_mode="pull")
    if reason:
        raise HTTPException(status_code=503, detail=reason)
    selected = frozenset(body.patient_ids)
    if any(not pid or len(pid) > 128 or pid != pid.strip() for pid in selected):
        raise HTTPException(status_code=422, detail="invalid_patient_ids")
    authorized = _patient_filter(api_key, settings)
    if authorized is not None and not all(authorized(pid) for pid in selected):
        raise HTTPException(status_code=403, detail="patient_scope_denied")
    dry_run = bool(settings.whatsapp_care_plan_dry_run)
    items = _call(
        care.collect_due,
        claim=body.claim,
        dry_run=dry_run,
        limit=body.limit,
        patient_filter=selected.__contains__,
        scope_maintenance=True,
    )
    return {"ok": True, "dry_run": dry_run, "items": items, "template_version": care.TEMPLATE_VERSION}


@router.post("/dispatches/{dispatch_id}/status")
def dispatch_status(
    dispatch_id: str,
    body: StatusIn,
    api_key: str = _smclick,
    settings: Settings = Depends(get_settings),
):
    result = _call(
        care.report_status, dispatch_id, body.model_dump(), patient_filter=_patient_filter(api_key, settings)
    )
    return {"ok": True, **result}


@router.post("/reports")
def reports(body: ReportIn, api_key: str = _smclick, settings: Settings = Depends(get_settings)):
    result = _call(care.record_report, body.model_dump(), patient_filter=_patient_filter(api_key, settings))
    return {"ok": True, **result}


# ------------------------------------------------------------------ admin


@router.get("/status")
def channel_status(_api_key: str = Depends(require_scope("admin")), settings: Settings = Depends(get_settings)):
    try:
        ready = care.schema_ready()
    except care.CareStoreUnavailable:
        ready = False
    return {
        "enabled": settings.whatsapp_care_plan_enabled,
        "mode": settings.whatsapp_care_plan_mode,
        "dry_run": settings.whatsapp_care_plan_dry_run,
        "template_version": care.TEMPLATE_VERSION,
        "templates_approved": (settings.whatsapp_care_plan_templates_approved_version or "") == care.TEMPLATE_VERSION,
        "schema_ready": ready,
        "gate": push.gate_reason(settings) or "open",
    }


@router.post("/retention/run")
def retention_run(apply: bool = False, _api_key: str = Depends(require_scope("admin"))):
    """Retenção mínima (90 dias). Sem ``apply=true`` só conta o que sairia."""
    return {"ok": True, **_call(care.purge_expired, apply=apply)}


@router.post("/push/run")
def push_run(
    limit: int = Query(50, ge=1, le=200),
    _api_key: str = Depends(require_scope("admin")),
    settings: Settings = Depends(get_settings),
):
    return {"ok": True, **_call(push.run_push_cycle, settings=settings, limit=limit)}
