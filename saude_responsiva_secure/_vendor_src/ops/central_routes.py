"""Leitura e escrita da Central Operacional no Core: alertas, planos de cuidado e transições de cuidado.

GET /api/v1/alerts, /api/v1/care-plans e /api/v1/care-transitions, com a mesma semântica de
GET /api/v1/visits: escopo ``wearables:read`` (chave do BFF), território obrigatório e aplicado
ANTES de LIMIT/OFFSET; sem território → 422 (fail-closed, inclusive para admin). O BFF da Web
autoriza o profissional no Identity (atribuições + capability) e audita antes de chamar aqui.

GET /api/v1/alerts/override-reasons devolve o catálogo de motivos de override.
GET /api/v1/scorecard devolve métricas agregadas por município/UBS (sem PII).

Escrita (``central:write``, chave de escrita do BFF da Web): POST /api/v1/alerts/{id}/commands,
POST /api/v1/care-plans, POST /api/v1/care-plans/{id}/commands, POST /api/v1/care-plans/{id}/items/{item}/appointment
(consulta/visita: CONFIRM, RESCHEDULE, CANCEL; migração 015) e POST /api/v1/care-transitions/{id}/commands.
O corpo traz ``actor_ref`` (web:<professional_id>), ``correlation_id`` (auditoria do Identity) e ``territories``
(território autorizado); o Core confere o território do registro na mesma transação (fora → 404).
Descartar, sobrescrever ou encerrar alerta exige ``override_reason`` e ``actor_role`` (migração 017).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from src.ops import central_commands as commands
from src.ops.central_store import ALERT_STATUSES, CentralConflict, CentralValidationError, list_alerts, list_care_plans, list_transitions
from src.ops.scorecard import build_scorecard, parse_window_days
from src.ops.operational_patients import (
    InvalidTerritoryScope,
    OperationalDbUnavailable,
    parse_territory_scopes,
)

try:
    from app.security.auth import require_scope
except ImportError:
    from src.security.auth import require_scope

CENTRAL_WRITE_SCOPE = "central:write"

router = APIRouter(prefix="/api/v1", tags=["central-operacional"])


def _scopes(municipality_id, ubs_id, microarea_id):
    try:
        territories = parse_territory_scopes(municipality_id=municipality_id, ubs_id=ubs_id, microarea_id=microarea_id)
    except InvalidTerritoryScope as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not territories:
        raise HTTPException(status_code=422, detail="território obrigatório")
    return territories


def _page(fn, territories, limit, offset, label, **kwargs):
    try:
        items, total = fn(territories, limit, offset, **kwargs)
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"{label} indisponíveis.") from exc
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/alerts/override-reasons")
def get_alert_override_reasons(_api_key: str = Depends(require_scope("wearables:read"))):
    """Catálogo padronizado de motivos para descartar, sobrescrever ou encerrar alerta."""
    return {
        "ok": True,
        "reasons": [
            {"code": "SENSOR_FALSE_ALARM", "label": "Falso alarme de sensor", "note_required": False},
            {"code": "MOTION_ARTIFACT", "label": "Artefato de movimento", "note_required": False},
            {"code": "ALREADY_EVALUATED_STABLE", "label": "Já avaliado / estável", "note_required": False},
            {"code": "CONDUCT_ADJUSTED", "label": "Conduta ajustada", "note_required": False},
            {"code": "READING_ERROR", "label": "Erro de leitura", "note_required": False},
            {"code": "OTHER", "label": "Outro", "note_required": True},
        ],
        "actor_roles": list(commands.ACTOR_ROLES),
        "commands": list(commands.ALERT_OVERRIDE_COMMANDS),
    }


@router.get("/scorecard")
def get_scorecard(
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    days: int = Query(default=30, ge=1, le=365),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Scorecard agregado pós-implantação. Sem PII de paciente. Território obrigatório."""
    territories = _scopes(municipality_id, ubs_id, microarea_id)
    try:
        parse_window_days(days)
        return build_scorecard(territories, days=days)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail="Scorecard indisponível.") from exc


@router.get("/alerts")
def get_alerts(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    status: Optional[str] = Query(default=None),
    alert_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Alertas da Central no território pedido pelo BFF (já autorizado no Identity)."""
    if status is not None and status not in ALERT_STATUSES:
        raise HTTPException(status_code=400, detail="status inválido")
    territories = _scopes(municipality_id, ubs_id, microarea_id)
    return _page(list_alerts, territories, limit, offset, "Alertas", status=status, alert_id=alert_id)


@router.get("/care-plans")
def get_care_plans(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    care_plan_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Planos de cuidado (WHATSAPP_CARE_PLAN, 008) dos pacientes do território; sem texto ao paciente."""
    territories = _scopes(municipality_id, ubs_id, microarea_id)
    return _page(list_care_plans, territories, limit, offset, "Planos de cuidado", care_plan_id=care_plan_id)


@router.get("/care-transitions")
def get_care_transitions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    municipality_id: List[str] = Query(default=[]),
    ubs_id: List[str] = Query(default=[]),
    microarea_id: List[str] = Query(default=[]),
    hospitalization_id: Optional[str] = Query(default=None, min_length=1, max_length=128),
    _api_key: str = Depends(require_scope("wearables:read")),
):
    """Internações e transições de cuidado (pós-alta) do território."""
    territories = _scopes(municipality_id, ubs_id, microarea_id)
    return _page(list_transitions, territories, limit, offset, "Transições", hospitalization_id=hospitalization_id)


# --------------------------------------------------------------------------- escrita (BFF da Web)

_MAX_BODY_KEYS = 20


def _command(fn, *args):
    try:
        return {"ok": True, "result": fn(*args)}
    except CentralValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except commands.CentralNotFound as exc:
        raise HTTPException(status_code=404, detail="não encontrado no território autorizado") from exc
    except CentralConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OperationalDbUnavailable as exc:
        raise HTTPException(status_code=503, detail="Central indisponível para escrita.") from exc


def _body(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict) or len(payload) > _MAX_BODY_KEYS:
        raise HTTPException(status_code=422, detail="corpo inválido")
    return payload


@router.post("/alerts/{alert_id}/commands")
def post_alert_command(alert_id: str, payload: Dict[str, Any] = Body(...),
                       _api_key: str = Depends(require_scope(CENTRAL_WRITE_SCOPE))):
    """Assumir, anotar, encaminhar, encerrar, descartar, sobrescrever ou reabrir um alerta do território autorizado."""
    return _command(commands.alert_command, alert_id, _body(payload))


@router.post("/care-plans", status_code=201)
def post_care_plan(payload: Dict[str, Any] = Body(...), _api_key: str = Depends(require_scope(CENTRAL_WRITE_SCOPE))):
    """Cria plano de cuidado para paciente do território autorizado."""
    return _command(commands.create_care_plan, _body(payload))


@router.post("/care-plans/{care_plan_id}/commands")
def post_care_plan_command(care_plan_id: str, payload: Dict[str, Any] = Body(...),
                           _api_key: str = Depends(require_scope(CENTRAL_WRITE_SCOPE))):
    """Edita status, itens, medicações, metas ou nota de um plano do território autorizado."""
    return _command(commands.update_care_plan, care_plan_id, _body(payload))


@router.post("/care-plans/{care_plan_id}/items/{care_plan_item_id}/appointment")
def post_care_plan_appointment(care_plan_id: str, care_plan_item_id: str, payload: Dict[str, Any] = Body(...),
                               _api_key: str = Depends(require_scope(CENTRAL_WRITE_SCOPE))):
    """Confirma, remarca ou cancela a consulta/visita de um item do plano (Central como fonte oficial; lembretes
    do WhatsApp seguem a consulta vigente e nunca a antiga/cancelada)."""
    return _command(commands.appointment_command, care_plan_id, care_plan_item_id, _body(payload))


@router.post("/care-transitions/{hospitalization_id}/commands")
def post_transition_command(hospitalization_id: str, payload: Dict[str, Any] = Body(...),
                            _api_key: str = Depends(require_scope(CENTRAL_WRITE_SCOPE))):
    """Registra acompanhamento ou atualiza o status da transição pós-alta de um episódio do território autorizado."""
    return _command(commands.transition_command, hospitalization_id, _body(payload))
