"""Executor: busca os devidos no Core, envia pelo SM Click e devolve o resultado.

Rodado por Cloud Run Job (``python -m app.connectors.smclick_care run``) acionado por
Cloud Scheduler a cada 5 min (criado PAUSADO). Regras:

- Desligado (``SMCLICK_CONNECTOR_ENABLED=false``): não chama nada.
- Dry-run do conector: ``GET /due?claim=false`` (conferência), monta os payloads e NÃO
  envia nem grava estado. Envio real exige enabled=true E dry_run=false.
- Envio real: confere os modelos aprovados ANTES de reservar; ``GET /due?claim=true``.
- Cada envio é gravado (SENDING) antes de chamar o provedor; o mesmo ``dispatch_id`` ou
  ``idempotency_key`` nunca é enviado duas vezes, mesmo entre execuções.
- WELCOME vai antes do clínico (o Core já segura o clínico até o recibo da apresentação).
- Aceite incerto (timeout, 5xx, resposta fora do formato): estado UNCERTAIN, nada é
  postado; o lease do Core expira e vira UNCERTAIN + item de revisão. Sem reenvio no escuro.
- Não enviou por decisão do conector ou recusa explícita: posta FAILED com o motivo.
- ``deferred_same_recipient``: não é falha definitiva; o Core devolve o envio a PENDING
  e a próxima janela tenta de novo, sem duplicar o ``dispatch_id``.
- Logs só com contagens e IDs opacos; nunca telefone, nome ou conteúdo.
"""

from __future__ import annotations

import logging
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .config import ConnectorSettings
from .core_client import CoreClient, CoreGateClosed, CoreRejected, CoreUnavailable
from .smclick_api import SmClickApi, SmClickRejected, SmClickUnavailable, Template
from . import store as st

logger = logging.getLogger("smclick_care.executor")

TEMPLATE_LANG = "pt_BR"
EXPECTED_TEMPLATES = tuple(
    f"next2u_{kind}_{role}_v1"
    for kind in ("welcome", "care_item", "medication_dose", "confirmed_event", "post_discharge_followup")
    for role in ("patient", "caregiver")
)
LEASE_SAFETY = timedelta(seconds=30)


def norm_label(value: Optional[str]) -> str:
    s = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return " ".join(s.casefold().split())


def approved_templates(smc: SmClickApi) -> Dict[str, Template]:
    out = {}
    for t in smc.list_templates():
        if t.status.upper() == "APPROVED" and t.lang == TEMPLATE_LANG:
            out[t.name] = t
    return out


def _forward_status(store: st.Store, core: CoreClient, dispatch_id: str, *, status: str, event_key: str,
                    error_code: Optional[str] = None, provider_message_id: Optional[str] = None,
                    occurred_at: Optional[str] = None) -> str:
    """Grava no outbox e tenta postar. Falha transitória fica PENDING (próxima execução)."""
    payload = {"dispatch_id": dispatch_id, "status": status, "provider_event_id": event_key,
               "error_code": error_code, "provider_message_id": provider_message_id, "occurred_at": occurred_at}
    if not store.record_event(event_key=event_key, event_name="connector-status", outcome="PENDING",
                              dispatch_id=dispatch_id, forward_kind="status", forward_payload=payload):
        return "DUPLICATE"
    return forward_one(store, core, event_key, "status", payload)[0]


def forward_one(store: st.Store, core: CoreClient, event_key: str, kind: str,
                payload: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    try:
        if kind == "status":
            core.post_status(payload["dispatch_id"], status=payload["status"],
                             provider_event_id=payload["provider_event_id"],
                             occurred_at=payload.get("occurred_at"),
                             provider_message_id=payload.get("provider_message_id"),
                             error_code=payload.get("error_code"))
            res: Dict[str, Any] = {}
        else:
            res = core.post_report(dispatch_id=payload["dispatch_id"], provider_event_id=payload["provider_event_id"],
                                   report_code=payload.get("report_code"), keyword=payload.get("keyword"),
                                   occurred_at=payload.get("occurred_at"))
    except (CoreUnavailable, CoreGateClosed) as exc:
        store.update_event(event_key, outcome="PENDING", error=str(exc))
        return "PENDING", {}
    except CoreRejected as exc:
        # 4xx: não adianta repetir (ex.: dispatch de outro paciente, payload inválido).
        store.update_event(event_key, outcome="REJECTED_BY_CORE", error=str(exc))
        return "REJECTED_BY_CORE", {}
    store.update_event(event_key, outcome="FORWARDED")
    return "FORWARDED", res or {}


def drain_outbox(store: st.Store, core: CoreClient, limit: int = 100) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for ev in store.pending_events(limit):
        r, _ = forward_one(store, core, ev["event_key"], ev["forward_kind"], ev["forward_payload"] or {})
        out[r] = out.get(r, 0) + 1
    return out


def build_send(item: Dict[str, Any], templates: Dict[str, Template]) -> Dict[str, Any]:
    meta = item.get("meta_template") or {}
    name = meta.get("name") or ""
    tpl = templates.get(name)
    return {"template": tpl, "template_name": name, "variables": meta.get("variables") or {},
            "language": meta.get("language")}


def run_once(settings: ConnectorSettings, *, core: Optional[CoreClient] = None, smc: Optional[SmClickApi] = None,
             store: Optional[st.Store] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    if not settings.enabled:
        return {"ran": False, "reason": "SMCLICK_CONNECTOR_ENABLED=false"}
    now = now or st.utcnow()
    summary: Dict[str, Any] = {"ran": True, "dry_run": settings.dry_run, "counts": {}}

    def bump(key: str) -> None:
        summary["counts"][key] = summary["counts"].get(key, 0) + 1

    def read_due(*, claim: bool) -> Dict[str, Any]:
        if settings.patient_allowlist:
            # Rota própria: Core antigo retorna 404, em vez de ignorar um filtro desconhecido.
            return core.due_scoped(limit=settings.due_limit, claim=claim, patient_ids=sorted(settings.patient_allowlist))
        return core.due(limit=settings.due_limit, claim=claim)

    try:
        templates = approved_templates(smc)
    except (SmClickUnavailable, SmClickRejected) as exc:
        return {**summary, "stopped": f"templates_unavailable:{exc}"}
    missing = [n for n in EXPECTED_TEMPLATES if n not in templates]
    summary["templates_missing"] = missing

    if settings.dry_run:
        # Conferência: não reserva, não envia, não grava estado.
        try:
            body = read_due(claim=False)
        except CoreGateClosed:
            return {**summary, "stopped": "core_503_gate_closed"}
        except (CoreUnavailable, CoreRejected) as exc:
            return {**summary, "stopped": f"core_error:{exc}"}
        for item in body.get("items") or []:
            if settings.patient_allowlist and item.get("patient_id") not in settings.patient_allowlist:
                bump("unexpected_patient_scope")
                continue
            plan = build_send(item, templates)
            bump("would_send" if plan["template"] else "would_block_template")
        return summary

    problems = settings.problems_for_send()
    if problems:
        return {**summary, "stopped": "config:" + "; ".join(problems)}
    if store is None or not store.schema_ready():
        return {**summary, "stopped": "connector_store_not_ready"}
    if missing:
        # Nunca reservar itens sem os 10 modelos aprovados: evita prender itens no lease.
        return {**summary, "stopped": "templates_not_approved"}

    with store.run_lock() as got:
        if not got:
            return {**summary, "stopped": "another_run_in_progress"}
        # Outbox compartilhada não contém IDs de paciente para aplicar o mesmo escopo.
        summary["outbox"] = {} if settings.patient_allowlist else drain_outbox(store, core)
        try:
            body = read_due(claim=True)
        except CoreGateClosed:
            return {**summary, "stopped": "core_503_gate_closed"}
        except (CoreUnavailable, CoreRejected) as exc:
            return {**summary, "stopped": f"core_error:{exc}"}
        if body.get("dry_run"):
            # Core em dry-run: itens já são DRY_RUN e o telefone vem mascarado.
            summary["counts"]["core_dry_run_items"] = len(body.get("items") or [])
            return summary
        items: List[Dict[str, Any]] = sorted(body.get("items") or [], key=lambda i: i.get("message_kind") != "WELCOME")
        for item in items:
            _process_item(item, settings=settings, core=core, smc=smc, store=store, templates=templates,
                          now=now, bump=bump)
    logger.info("smclick_connector run: %s", summary["counts"])
    return summary


def _process_item(item, *, settings, core, smc, store, templates, now, bump) -> None:
    if settings.patient_allowlist and item.get("patient_id") not in settings.patient_allowlist:
        bump("unexpected_patient_scope")
        return
    did = item.get("dispatch_id") or ""
    key = item.get("idempotency_key") or ""
    recipient = item.get("recipient") or {}
    phone = recipient.get("phone_e164") or ""
    if item.get("dry_run") or not item.get("claim_token") or "*" in phone or not did or not key:
        bump("skipped_not_sendable")
        return
    if store.known(did, key):
        bump("skipped_already_known")
        return
    phone_hash = settings.phone_hash(phone)
    plan = build_send(item, templates)
    reply_map = {norm_label(o.get("label")): o.get("code") for o in item.get("reply_options") or [] if o.get("code")}
    base = dict(dispatch_id=did, idempotency_key=key, consent_id=recipient.get("consent_id") or "",
                message_kind=item.get("message_kind") or "", template_name=plan["template_name"],
                phone_hash=phone_hash or "none", reply_map=reply_map, lease_until=item.get("lease_until"))

    block = None
    lease = st.parse_ts(item.get("lease_until"))
    if not lease or lease - LEASE_SAFETY <= now:
        block = "lease_expired_before_send"
    elif not plan["template"] or (plan["language"] and plan["language"] != TEMPLATE_LANG):
        block = "template_not_approved"
    elif not phone_hash:
        block = "invalid_phone"
    elif store.has_unbound_for_phone(phone_hash, now - timedelta(minutes=settings.bind_window_minutes)):
        # Dois envios em voo para o mesmo telefone tornariam a correlação ambígua.
        block = "deferred_same_recipient"
    if block:
        if block == "deferred_same_recipient":
            if store.reserve(**base, state=st.DEFERRED, error_code=block):
                stamp = now.astimezone(now.tzinfo).strftime("%Y%m%dT%H%M%S")
                _forward_status(
                    store, core, did, status="FAILED",
                    event_key=f"smcconn:{did}:deferred:{stamp}",
                    error_code=block,
                )
            bump(f"blocked_{block}")
            return
        if store.reserve(**base, state=st.BLOCKED, error_code=block):
            _forward_status(store, core, did, status="FAILED", event_key=f"smcconn:{did}:blocked", error_code=block)
        bump(f"blocked_{block}")
        return

    if not store.reserve(**base, state=st.SENDING):
        bump("skipped_already_known")
        return
    try:
        smc.send_template(phone_e164=phone, template_id=plan["template"].id, variables=plan["variables"])
    except SmClickRejected as exc:
        store.set_state(did, st.REJECTED, error_code=f"smclick_{exc.code}")
        _forward_status(store, core, did, status="FAILED", event_key=f"smcconn:{did}:rejected",
                        error_code=f"smclick_{exc.code}")
        bump("rejected")
        return
    except SmClickUnavailable as exc:
        store.set_state(did, st.UNCERTAIN, error_code=f"smclick_{exc}")
        bump("uncertain")
        return
    store.set_state(did, st.ACCEPTED, accepted=True)
    bump("accepted")
