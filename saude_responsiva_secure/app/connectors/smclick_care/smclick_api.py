"""Adaptador da API pública do SM Click.

CONFIRMADO na documentação pública (OpenAPI em
https://docs-new.smclick.com.br/generated/openapi.json, consultada em 10/12/2026):
- Base ``https://api.smclick.com.br``; autenticação por header ``X-API-KEY``.
- ``POST /instances/messages`` com ``{"instance", "type": "template", "content":
  {"telephone", "template_id", "variables": {"body": [...]}}}`` (variação "Template com
  variaveis", só WhatsApp API Oficial). Resposta 200: ``{"status": true, "message": ...}``;
  400: ``{"status": false, "message": ...}``.
- ``GET /instances/{instance_id}/templates/`` → ``data: [{id, name, category, lang, status}]``.
- ``GET /attendances/chats/message?protocol=N`` → mensagens da conversa (id, from_me, stage,
  quoted, ...).
- ``POST /instances/messages`` com ``type: text`` e ``content: {telephone, message}``.

NÃO CONFIRMADO (isolado aqui e marcado ``A CONFIRMAR``):
- A resposta do envio NÃO traz ID da mensagem no exemplo documentado. Por isso o
  conector não presume ID no aceite: ``provider_message_id`` só é vinculado pelo
  evento de webhook ``new-chat-message-processing/sent`` (ver webhook.py).
- Se o 200 com ``status: true`` significa "aceito pela Meta" ou só "enfileirado".
- Códigos de erro além dos exemplos 400; limite de taxa.
- Telefone sem "+" (o exemplo usa ``5511999999999``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("smclick_care.api")


class SmClickUnavailable(RuntimeError):
    """Falha de transporte/5xx: aceitação INCERTA (não reenviar no escuro)."""


class SmClickRejected(RuntimeError):
    """Recusa explícita (4xx ou status=false): não saiu."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Template:
    id: str
    name: str
    lang: str
    status: str
    category: str


# A CONFIRMAR com o SM Click/Meta: ordem posicional das variáveis do corpo. Usamos a do
# pacote técnico (Rafael, 10/12/2026, pág. 2–3): nome → conteudo → quando, só as presentes.
BODY_VARIABLE_ORDER = ("nome", "conteudo", "quando")


def body_variables(variables: Dict[str, Any]) -> List[str]:
    return [str(variables[k]) for k in BODY_VARIABLE_ORDER if k in (variables or {})]


def to_smclick_phone(phone_e164: str) -> str:
    """'+5521...' → '5521...' (formato do exemplo oficial). A CONFIRMAR: DDI obrigatório."""
    digits = "".join(ch for ch in phone_e164 or "" if ch.isdigit())
    if len(digits) < 12 or not digits.startswith("55"):
        raise SmClickRejected("invalid_phone", "telefone fora do formato BR com DDI")
    return digits


class SmClickApi:
    def __init__(self, base_url: str, api_token: str, instance_id: str, *, timeout: float = 15.0,
                 transport: Optional[httpx.BaseTransport] = None):
        if not base_url.startswith("https://"):
            raise ValueError("SM Click precisa ser https")
        if not api_token or not instance_id:
            raise ValueError("token e instância do SM Click são obrigatórios")
        self._instance = instance_id
        self._client = httpx.Client(
            base_url=base_url,
            headers={"X-API-KEY": api_token, "Content-Type": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    @property
    def instance_id(self) -> str:
        return self._instance

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ leitura
    def list_templates(self) -> List[Template]:
        try:
            r = self._client.get(f"/instances/{self._instance}/templates/")
        except httpx.HTTPError as exc:
            raise SmClickUnavailable(type(exc).__name__) from None
        if r.status_code >= 500:
            raise SmClickUnavailable(f"http_{r.status_code}")
        if r.status_code >= 400:
            raise SmClickRejected(f"http_{r.status_code}")
        out = []
        for t in (r.json() or {}).get("data") or []:
            out.append(Template(str(t.get("id")), str(t.get("name")), str(t.get("lang") or ""),
                                str(t.get("status") or ""), str(t.get("category") or "")))
        return out

    def chat_messages(self, protocol: Any) -> List[Dict[str, Any]]:
        try:
            r = self._client.get("/attendances/chats/message", params={"protocol": protocol})
        except httpx.HTTPError as exc:
            raise SmClickUnavailable(type(exc).__name__) from None
        if r.status_code >= 400:
            raise SmClickUnavailable(f"http_{r.status_code}")
        return list((r.json() or {}).get("results") or [])

    # ------------------------------------------------------------------ envio
    def _post_message(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            r = self._client.post("/instances/messages", json=payload)
        except httpx.TimeoutException:
            raise SmClickUnavailable("timeout") from None
        except httpx.HTTPError as exc:
            raise SmClickUnavailable(type(exc).__name__) from None
        if r.status_code >= 500 or r.status_code == 429:
            raise SmClickUnavailable(f"http_{r.status_code}")
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400:
            raise SmClickRejected(f"http_{r.status_code}", str(body.get("message") or "")[:200])
        if body.get("status") is False:
            raise SmClickRejected("status_false", str(body.get("message") or "")[:200])
        if body.get("status") is not True:
            # 2xx sem o formato documentado: não sabemos se saiu.
            raise SmClickUnavailable("unexpected_body")
        return body

    def send_template(self, *, phone_e164: str, template_id: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "instance": self._instance,
            "type": "template",
            "content": {
                "telephone": to_smclick_phone(phone_e164),
                "template_id": template_id,
                "variables": {"body": body_variables(variables)},
            },
        }
        return self._post_message(payload)

    def send_text(self, *, phone_e164: str, message: str) -> Dict[str, Any]:
        """Só dentro da janela de 24 h aberta pela resposta do paciente."""
        payload = {
            "instance": self._instance,
            "type": "text",
            "content": {"telephone": to_smclick_phone(phone_e164), "message": message},
        }
        return self._post_message(payload)
