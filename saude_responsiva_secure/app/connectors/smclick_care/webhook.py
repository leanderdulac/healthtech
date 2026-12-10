"""Receptor de webhook do SM Click → /status e /reports do Core.

O que a documentação do SM Click confirma (docs-new.smclick.com.br/docs/gestor/atendimentos/webhooks/
e coleção Postman 27810792/2sAYBYgqT9, consultadas em 10/12/2026):
- POST JSON ``{"event", "event_time", "infos": {"chat": {...}, "message": {...}}}``.
- "O aviso não leva token, cabeçalho nem assinatura"; 1 webhook por conta, sem filtro de
  instância; reenvia uma vez em falha e depois só manual.
- ``new-chat-message``: mensagem recebida OU enviada; ``message.stage`` ∈ processing, sent,
  received, failed, excluded; ``from_me``; ``type`` (text, list_response, template, ...);
  ``quoted`` = mensagem citada na resposta.
- ``new-chat-message-processing`` → ``new-chat-message-sent`` (whatsapp_id preenchido =
  aceito pelo WhatsApp).
- NÃO há evento de entregue/lido nem evento próprio de resposta de botão.

Defesas, já que não há assinatura:
1. token secreto no caminho da URL (comparação em tempo constante; erro = 404);
2. só a instância configurada (``SMCLICK_INSTANCE_ID``);
3. só eventos de mensagem; o ID da mensagem é conferido na API do SM Click
   (``GET /attendances/chats/message?protocol=``) antes de qualquer efeito;
4. limite de requisições por minuto; corpo até 256 KB;
5. correlação só por ID de mensagem (``quoted``) ou, sem citação, só se TODOS os envios
   recentes para aquele telefone forem do mesmo consentimento. Telefone compartilhado
   ambíguo → nada é postado (fica registrado como AMBIGUOUS para a equipe).

Nunca grava nem loga telefone (só hash ``ph1.``), texto, nome ou payload bruto.
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
import unicodedata
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import ConnectorSettings
from .core_client import CoreClient
from .executor import forward_one, norm_label
from .smclick_api import SmClickApi, SmClickRejected, SmClickUnavailable
from . import store as st

logger = logging.getLogger("smclick_care.webhook")

MESSAGE_EVENTS = {"new-chat-message", "new-chat-message-processing", "new-chat-message-sent"}
OPT_OUT_KEYWORDS = {"SAIR", "PARAR", "STOP", "CANCELAR", "DESCADASTRAR"}
MAX_BODY_BYTES = 256 * 1024


class Rejected(Exception):
    def __init__(self, status: int, outcome: str):
        super().__init__(outcome)
        self.status = status
        self.outcome = outcome


def normalize_keyword(value: Optional[str]) -> Optional[str]:
    s = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    s = "".join(ch for ch in s if ch.isalpha()).upper()
    return s or None


# ---------------------------------------------------------------------------- adaptadores
# A CONFIRMAR com o SM Click: onde vem o texto do botão/lista e o nome do modelo enviado.


def extract_reply_text(message: Dict[str, Any]) -> str:
    content = message.get("content") or {}
    if isinstance(content, str):
        return content
    for key in ("text", "title", "button_text", "selected_row_title", "body"):
        val = content.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, dict):
            for k2 in ("title", "text"):
                if isinstance(val.get(k2), str):
                    return val[k2]
    return ""


def extract_template_name(message: Dict[str, Any]) -> Optional[str]:
    content = message.get("content") or {}
    meta = message.get("metadata") or {}
    for src in (content if isinstance(content, dict) else {}, meta):
        for key in ("template_name", "name", "template"):
            val = src.get(key)
            if isinstance(val, str) and val.startswith("next2u_"):
                return val
            if isinstance(val, dict) and isinstance(val.get("name"), str):
                return val["name"]
    return None


def quoted_refs(message: Dict[str, Any]) -> List[str]:
    q = message.get("quoted")
    if not q:
        return []
    if isinstance(q, str):
        return [q]
    if isinstance(q, dict):
        return [str(q[k]) for k in ("id", "whatsapp_id", "message_id") if q.get(k)]
    return []


# ---------------------------------------------------------------------------- limite


class RateLimiter:
    def __init__(self, per_minute: int = 300):
        self.per_minute = per_minute
        self._hits: List[float] = []
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            self._hits = [t for t in self._hits if now - t < 60]
            if len(self._hits) >= self.per_minute:
                return False
            self._hits.append(now)
            return True


# ---------------------------------------------------------------------------- núcleo


def check_token(settings: ConnectorSettings, token: str) -> None:
    try:
        expected = settings.webhook_path_token()
    except ValueError:
        raise Rejected(503, "webhook_secret_missing") from None
    if not hmac.compare_digest(expected, token or ""):
        raise Rejected(404, "not_found")


def handle_event(payload: Dict[str, Any], *, settings: ConnectorSettings, store: st.Store, core: CoreClient,
                 smc: Optional[SmClickApi]) -> Dict[str, Any]:
    if not settings.enabled:
        raise Rejected(503, "connector_disabled")
    if not isinstance(payload, dict):
        raise Rejected(400, "invalid_body")
    event = payload.get("event")
    infos = payload.get("infos") or {}
    chat = infos.get("chat") or {}
    message = infos.get("message") or {}
    if event not in MESSAGE_EVENTS:
        return {"outcome": "IGNORED_EVENT"}
    instance = (message.get("instance") or chat.get("instance") or {}).get("id")
    if not settings.smclick_instance_id or instance != settings.smclick_instance_id:
        return {"outcome": "IGNORED_INSTANCE"}
    if message.get("internal") or chat.get("group"):
        return {"outcome": "IGNORED_INTERNAL_OR_GROUP"}
    message_id = str(message.get("id") or "")
    if not message_id:
        raise Rejected(400, "missing_message_id")
    from_me = bool(message.get("from_me"))
    stage = str(message.get("stage") or "")
    phase = "reply" if not from_me else ("failed" if stage == "failed" or message.get("fail_reason") else
                                         "sent" if stage == "sent" or event == "new-chat-message-sent" else "processing")
    event_key = f"smc:{message_id}:{phase}"

    if settings.webhook_verify_via_api:
        _verify(smc, chat.get("protocol"), message_id, from_me)

    now = st.utcnow()
    occurred = message.get("sent_at") or payload.get("event_time")
    phone = (chat.get("contact") or {}).get("telephone")
    phone_hash = settings.phone_hash(phone)

    if from_me:
        return _handle_outgoing(event_key, event, message, phase, phone_hash, occurred, settings, store, core, now)
    return _handle_reply(event_key, event, message, phone, phone_hash, occurred, settings, store, core, smc, now)


def _verify(smc: Optional[SmClickApi], protocol: Any, message_id: str, from_me: bool) -> None:
    if smc is None or protocol in (None, ""):
        raise Rejected(400, "unverifiable")
    try:
        msgs = smc.chat_messages(protocol)
    except (SmClickUnavailable, SmClickRejected):
        raise Rejected(503, "verify_unavailable") from None
    for m in msgs:
        if str(m.get("id")) == message_id and bool(m.get("from_me")) == from_me:
            return
    raise Rejected(403, "unverified_message")


def _handle_outgoing(event_key, event, message, phase, phone_hash, occurred, settings, store, core, now):
    message_id = str(message.get("id"))
    whatsapp_id = message.get("whatsapp_id")
    if message.get("type") not in settings.sent_message_types:
        return {"outcome": "IGNORED_NOT_CONNECTOR_TYPE"}
    bound = [d for d in store.by_provider_ref([message_id]) if d["state"] == st.BOUND]
    dispatch = bound[0] if len(bound) == 1 else None
    if dispatch is None and phone_hash:
        candidates = store.bind_candidates(phone_hash, now - timedelta(minutes=settings.bind_window_minutes))
        tname = extract_template_name(message)
        if tname:
            candidates = [c for c in candidates if c["template_name"] == tname]
        if len(candidates) == 1 and store.bind(candidates[0]["dispatch_id"], message_id=message_id,
                                               whatsapp_id=whatsapp_id):
            dispatch = store.get_dispatch(candidates[0]["dispatch_id"])
        elif len(candidates) > 1:
            store.record_event(event_key=event_key, event_name=event, outcome="AMBIGUOUS")
            return {"outcome": "AMBIGUOUS"}
    if dispatch is None:
        # Mensagem de atendente/campanha ou envio nosso não correlacionável.
        store.record_event(event_key=event_key, event_name=event, outcome="UNMATCHED")
        return {"outcome": "UNMATCHED"}
    if phase == "processing":
        store.record_event(event_key=event_key, event_name=event, outcome="BOUND", dispatch_id=dispatch["dispatch_id"])
        return {"outcome": "BOUND"}
    status = "FAILED" if phase == "failed" else "SENT"
    payload = {"dispatch_id": dispatch["dispatch_id"], "status": status, "provider_event_id": event_key,
               "provider_message_id": whatsapp_id or message_id, "occurred_at": occurred,
               "error_code": "smclick_stage_failed" if status == "FAILED" else None}
    if not store.record_event(event_key=event_key, event_name=event, outcome="PENDING",
                              dispatch_id=dispatch["dispatch_id"], forward_kind="status", forward_payload=payload):
        return {"outcome": "DUPLICATE"}
    if settings.dry_run:
        store.update_event(event_key, outcome="DRY_RUN")
        return {"outcome": "DRY_RUN"}
    outcome, _ = forward_one(store, core, event_key, "status", payload)
    return {"outcome": outcome}


def _resolve_reply_dispatch(message, phone_hash, keyword, settings, store, now) -> Tuple[Optional[Dict], str]:
    by_quote = store.by_provider_ref(quoted_refs(message))
    if len(by_quote) == 1:
        return by_quote[0], "quoted"
    if len(by_quote) > 1:
        return None, "AMBIGUOUS"
    if not phone_hash:
        return None, "UNMATCHED"
    window = timedelta(days=settings.unquoted_fallback_days) if keyword else timedelta(hours=settings.reply_window_hours)
    recent = store.bound_for_phone(phone_hash, now - window)
    if not recent:
        return None, "UNMATCHED"
    if len({d["consent_id"] for d in recent}) != 1:
        return None, "AMBIGUOUS"  # telefone compartilhado: não adivinhar
    return recent[-1], "phone_single_consent"


def _handle_reply(event_key, event, message, phone, phone_hash, occurred, settings, store, core, smc, now):
    text = extract_reply_text(message)
    kw = normalize_keyword(text)
    keyword = kw if kw in OPT_OUT_KEYWORDS else None
    dispatch, how = _resolve_reply_dispatch(message, phone_hash, keyword, settings, store, now)
    if dispatch is None:
        store.record_event(event_key=event_key, event_name=event, outcome=how)
        return {"outcome": how}
    reply_map = json.loads(dispatch.get("reply_map") or "{}")
    code = None if keyword else (reply_map.get(norm_label(text)) or "OTHER")
    # Texto livre nunca vai ao Core: vira OTHER (revisão humana). Só a palavra de opt-out segue.
    payload = {"dispatch_id": dispatch["dispatch_id"], "provider_event_id": event_key,
               "report_code": code, "keyword": keyword, "occurred_at": occurred}
    if not store.record_event(event_key=event_key, event_name=event, outcome="PENDING",
                              dispatch_id=dispatch["dispatch_id"], forward_kind="report", forward_payload=payload):
        return {"outcome": "DUPLICATE"}  # não responde de novo
    if settings.dry_run:
        store.update_event(event_key, outcome="DRY_RUN")
        return {"outcome": "DRY_RUN", "matched_by": how}
    outcome, res = forward_one(store, core, event_key, "report", payload)
    reply_text = (res or {}).get("suggested_reply_text")
    if outcome == "FORWARDED" and reply_text and not res.get("duplicate") and settings.send_replies and smc and phone:
        try:
            smc.send_text(phone_e164="+" + "".join(ch for ch in phone if ch.isdigit()), message=reply_text)
            store.update_event(event_key, outcome="FORWARDED", reply_sent=True)
        except (SmClickUnavailable, SmClickRejected) as exc:
            store.update_event(event_key, outcome="FORWARDED", error=f"reply_failed:{exc}")
    return {"outcome": outcome, "matched_by": how}


# ---------------------------------------------------------------------------- app HTTP


def create_app(settings: Optional[ConnectorSettings] = None, *, store: Optional[st.Store] = None,
               core: Optional[CoreClient] = None, smc: Optional[SmClickApi] = None,
               limiter: Optional[RateLimiter] = None):
    settings = settings or ConnectorSettings.from_env()
    limiter = limiter or RateLimiter()
    state: Dict[str, Any] = {"store": store, "core": core, "smc": smc}

    def deps():
        if state["store"] is None:
            state["store"] = st.Store.from_url(settings.database_url)
        if state["core"] is None:
            state["core"] = CoreClient(settings.core_base_url, settings.core_api_key, timeout=settings.http_timeout_seconds)
        if state["smc"] is None and settings.smclick_api_token and settings.smclick_instance_id:
            state["smc"] = SmClickApi(settings.smclick_base_url, settings.smclick_api_token,
                                      settings.smclick_instance_id, timeout=settings.http_timeout_seconds)
        return state["store"], state["core"], state["smc"]

    app = FastAPI(title="SM Click connector webhook", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "enabled": settings.enabled, "dry_run": settings.dry_run}

    @app.post("/smclick/webhook/{token}")
    async def receive(token: str, request: Request):
        try:
            check_token(settings, token)
            if not limiter.allow():
                raise Rejected(429, "rate_limited")
            if not settings.enabled:
                # Conector desligado: responde 2xx rápido (o SM Click só reenvia 1x e depois exige
                # reenvio manual) e DESCARTA o evento: sem leitura do corpo, sem banco, sem Core, sem log de conteúdo.
                return {"ok": True, "outcome": "DISABLED_DROPPED"}
            raw = await request.body()
            if len(raw) > MAX_BODY_BYTES:
                raise Rejected(413, "too_large")
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                raise Rejected(400, "invalid_json") from None
            store_, core_, smc_ = deps()
            result = handle_event(payload, settings=settings, store=store_, core=core_, smc=smc_)
        except Rejected as exc:
            if exc.status != 404:
                logger.info("smclick webhook rejeitado: %s", exc.outcome)
            return JSONResponse({"ok": False, "outcome": exc.outcome if exc.status != 404 else "not_found"},
                                status_code=exc.status)
        logger.info("smclick webhook: %s", result.get("outcome"))
        return {"ok": True, **result}

    return app
