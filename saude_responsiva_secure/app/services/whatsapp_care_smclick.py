"""Adaptador SM Click (push) e ciclo de despacho — atrás de feature flag.

Modo padrão do contrato é PULL (o SM Click busca ``GET /api/v1/whatsapp-care/due``).
Este módulo existe para o modo PUSH (``WHATSAPP_CARE_PLAN_MODE=push``), em que o
Core chama o SM Click. Travas, em ordem:

1. ``WHATSAPP_CARE_PLAN_ENABLED`` precisa ser true (padrão false);
2. ``WHATSAPP_CARE_PLAN_TEMPLATES_APPROVED_VERSION`` precisa bater com a versão
   dos textos (aprovação clínica);
3. ``WHATSAPP_CARE_PLAN_DRY_RUN`` (padrão true) → nenhum HTTP sai; o envio fica
   ``DRY_RUN`` no log;
4. só com dry-run false, URL https e token o adaptador real é construído.

O formato do POST abaixo é PROPOSTO: a API de disparo do SM Click para esta
instância ainda não foi confirmada (pendência na doc de integração).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Protocol

from app.services import whatsapp_care as care

logger = logging.getLogger(__name__)


class FeatureDisabled(RuntimeError):
    """Canal desligado ou trava não satisfeita."""


@dataclass
class SendResult:
    accepted: bool
    provider_message_id: Optional[str] = None
    uncertain: bool = False
    error_code: Optional[str] = None


class Adapter(Protocol):
    def send(self, item: Dict[str, Any]) -> SendResult: ...


def gate_reason(settings, *, require_mode: Optional[str] = None) -> Optional[str]:
    """None quando liberado; senão o motivo (para 503)."""
    if not settings.whatsapp_care_plan_enabled:
        return "Canal WhatsApp de plano de cuidado desligado (WHATSAPP_CARE_PLAN_ENABLED=false)."
    if (settings.whatsapp_care_plan_templates_approved_version or "").strip() != care.TEMPLATE_VERSION:
        return (
            "Textos das mensagens ainda não aprovados clinicamente "
            f"(versão atual {care.TEMPLATE_VERSION})."
        )
    if require_mode and settings.whatsapp_care_plan_mode != require_mode:
        return f"Modo {settings.whatsapp_care_plan_mode}; esta operação exige modo {require_mode}."
    return None


class SmClickPushAdapter:
    """POST de disparo no SM Click. Só construído fora de dry-run."""

    def __init__(self, url: str, token: str, timeout: float = 10.0, transport: Any = None):
        if not url.startswith("https://"):
            raise FeatureDisabled("SMCLICK_PUSH_URL precisa ser https.")
        if not token:
            raise FeatureDisabled("SMCLICK_PUSH_TOKEN ausente.")
        self._url = url
        self._token = token
        self._timeout = timeout
        self._transport = transport

    def send(self, item: Dict[str, Any]) -> SendResult:
        import httpx

        payload = {
            "external_id": item["dispatch_id"],
            "idempotency_key": item["idempotency_key"],
            "to": item["recipient"]["phone_e164"],
            "text": item["message_text"],
            "meta_template": item.get("meta_template"),
            "reply_options": item["reply_options"],
            "metadata": {
                "message_kind": item["message_kind"],
                "template_version": item["template_version"],
                "scheduled_for": item["scheduled_for"],
            },
        }
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Idempotency-Key": item["idempotency_key"],
        }
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(self._url, json=payload, headers=headers)
        except httpx.TimeoutException:
            return SendResult(False, uncertain=True, error_code="timeout")
        except httpx.HTTPError as exc:
            return SendResult(False, uncertain=True, error_code=type(exc).__name__)
        if 200 <= response.status_code < 300:
            try:
                body = response.json()
            except ValueError:
                body = {}
            return SendResult(True, provider_message_id=str(body.get("id") or body.get("message_id") or "") or None)
        if response.status_code >= 500:
            return SendResult(False, uncertain=True, error_code=f"http_{response.status_code}")
        return SendResult(False, error_code=f"http_{response.status_code}")


def build_adapter(settings, transport: Any = None) -> Optional[Adapter]:
    if settings.whatsapp_care_plan_dry_run:
        return None
    return SmClickPushAdapter(
        settings.smclick_push_url,
        settings.smclick_push_token,
        float(settings.smclick_push_timeout_seconds),
        transport=transport,
    )


def run_push_cycle(
    *,
    settings,
    now: Optional[datetime] = None,
    adapter: Optional[Adapter] = None,
    limit: int = 50,
    patient_filter: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    reason = gate_reason(settings, require_mode="push")
    if reason:
        raise FeatureDisabled(reason)
    dry_run = bool(settings.whatsapp_care_plan_dry_run)
    if not dry_run and adapter is None:
        adapter = build_adapter(settings)
    items = care.collect_due(now=now, claim=True, dry_run=dry_run, limit=limit, patient_filter=patient_filter)
    results: List[Dict[str, Any]] = []
    for item in items:
        did = item["dispatch_id"]
        if dry_run:
            results.append({"dispatch_id": did, "status": "DRY_RUN", "message_text": item["message_text"]})
            continue
        outcome = adapter.send(item)
        event_id = f"core-push.{did}.{item['claim_token']}"
        if outcome.accepted:
            care.report_status(
                did,
                {"status": "SENT", "provider_event_id": event_id, "provider_message_id": outcome.provider_message_id},
            )
            results.append({"dispatch_id": did, "status": "SENT"})
        elif outcome.uncertain:
            # Resultado incerto: não reenviar às cegas; equipe decide.
            care.mark_uncertain(did, outcome.error_code or "uncertain")
            results.append({"dispatch_id": did, "status": "UNCERTAIN"})
        else:
            care.report_status(did, {"status": "FAILED", "provider_event_id": event_id, "error_code": outcome.error_code})
            results.append({"dispatch_id": did, "status": "FAILED"})
    logger.info("Ciclo push WhatsApp: %d itens (dry_run=%s)", len(results), dry_run)
    return {"dry_run": dry_run, "processed": len(results), "results": results}
