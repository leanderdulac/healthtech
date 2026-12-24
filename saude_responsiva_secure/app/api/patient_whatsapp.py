"""Overview e comando de 1 clique dos lembretes WhatsApp do prontuário."""

from __future__ import annotations

from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.security.auth import CARE_PLAN_WRITE_SCOPE, mask_api_key, require_scope
from app.services import whatsapp_care as care
from app.services import whatsapp_enrollment as enrollment

router = APIRouter(prefix="/api/v1/patients", tags=["whatsapp-care"])

_write = Depends(require_scope(CARE_PLAN_WRITE_SCOPE))


class MedicationTimesIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    dosage: Optional[str] = Field(default="", max_length=200)
    times: List[str] = Field(..., min_length=1, max_length=6)
    days_of_week: Optional[List[int]] = None


class CommandIn(BaseModel):
    command: str = Field(..., min_length=3, max_length=80)
    reconciled_by: Optional[str] = Field(default=None, max_length=128)
    medications: Optional[List[MedicationTimesIn]] = None


def _load_patient(patient_id: str) -> dict[str, Any]:
    from src.ops.operational_patients import OperationalDbUnavailable, get_patient

    try:
        patient = get_patient(patient_id)
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail="Cadastro operacional indisponível.") from exc
    if patient is None:
        raise HTTPException(status_code=404, detail="Paciente operacional não encontrado.")
    return patient


def _call(fn, *args, **kwargs):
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
    except care.CareStoreUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/{patient_id}/whatsapp")
def patient_whatsapp_overview(patient_id: str, _api_key: str = _write):
    patient = _load_patient(patient_id)
    return enrollment.overview(patient)


@router.post("/{patient_id}/whatsapp/commands")
def patient_whatsapp_command(patient_id: str, body: CommandIn, api_key: str = _write):
    patient = _load_patient(patient_id)
    return _call(enrollment.run_command, patient, body.model_dump(), mask_api_key(api_key))
