"""Configuração do conector, só por variáveis de ambiente (segredos via Secret Manager)."""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass, field
from typing import FrozenSet, Optional


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    return int(raw) if raw else default


def _set(name: str) -> FrozenSet[str]:
    return frozenset(x.strip() for x in (os.getenv(name) or "").split(",") if x.strip())


@dataclass(frozen=True)
class ConnectorSettings:
    # Interruptores. Os dois precisam estar certos para sair mensagem real.
    enabled: bool = False
    dry_run: bool = True
    send_replies: bool = False  # responder ao paciente com o texto sugerido pelo Core

    # Core
    core_base_url: str = ""
    core_api_key: str = field(default="", repr=False)
    due_limit: int = 50

    # SM Click (API pública confirmada: https://api.smclick.com.br, header X-API-KEY)
    smclick_base_url: str = "https://api.smclick.com.br"
    smclick_api_token: str = field(default="", repr=False)
    smclick_instance_id: str = ""
    http_timeout_seconds: float = 15.0

    # Webhook: a SM Click NÃO assina nem manda token (doc oficial). A URL cadastrada
    # carrega um token derivado deste segredo; o mesmo segredo deriva a chave do hash
    # de telefone usado na correlação (nunca gravamos telefone em claro).
    webhook_secret: str = field(default="", repr=False)
    webhook_verify_via_api: bool = True

    # Homologação: se preenchido, só estes patient_id podem receber envio real.
    patient_allowlist: FrozenSet[str] = frozenset()

    # Correlação
    bind_window_minutes: int = 15
    reply_window_hours: int = 72
    unquoted_fallback_days: int = 30
    # Tipos de mensagem do evento "enviada" que contam como envio do conector (a confirmar).
    sent_message_types: FrozenSet[str] = frozenset({"template"})

    # Store próprio (tabelas smc_conn_*; pode ser o mesmo Cloud SQL do Core)
    database_url: str = field(default="", repr=False)
    retention_days: int = 90

    @classmethod
    def from_env(cls) -> "ConnectorSettings":
        return cls(
            enabled=_bool("SMCLICK_CONNECTOR_ENABLED", False),
            dry_run=_bool("SMCLICK_CONNECTOR_DRY_RUN", True),
            send_replies=_bool("SMCLICK_CONNECTOR_SEND_REPLIES", False),
            core_base_url=(os.getenv("SMCLICK_CONNECTOR_CORE_BASE_URL") or "").rstrip("/"),
            core_api_key=os.getenv("SMCLICK_CARE_PLAN_API_KEY") or "",
            due_limit=_int("SMCLICK_CONNECTOR_DUE_LIMIT", 50),
            smclick_base_url=(os.getenv("SMCLICK_API_BASE_URL") or "https://api.smclick.com.br").rstrip("/"),
            smclick_api_token=os.getenv("SMCLICK_API_TOKEN") or "",
            smclick_instance_id=(os.getenv("SMCLICK_INSTANCE_ID") or "").strip(),
            http_timeout_seconds=float(os.getenv("SMCLICK_CONNECTOR_HTTP_TIMEOUT") or 15),
            webhook_secret=os.getenv("SMCLICK_WEBHOOK_SECRET") or "",
            webhook_verify_via_api=_bool("SMCLICK_WEBHOOK_VERIFY_VIA_API", True),
            patient_allowlist=_set("SMCLICK_CONNECTOR_PATIENT_ALLOWLIST"),
            bind_window_minutes=_int("SMCLICK_CONNECTOR_BIND_WINDOW_MINUTES", 15),
            reply_window_hours=_int("SMCLICK_CONNECTOR_REPLY_WINDOW_HOURS", 72),
            unquoted_fallback_days=_int("SMCLICK_CONNECTOR_UNQUOTED_FALLBACK_DAYS", 30),
            sent_message_types=_set("SMCLICK_CONNECTOR_SENT_MESSAGE_TYPES") or frozenset({"template"}),
            database_url=os.getenv("SMCLICK_CONNECTOR_DATABASE_URL") or os.getenv("DATABASE_URL") or "",
            retention_days=_int("SMCLICK_CONNECTOR_RETENTION_DAYS", 90),
        )

    # ------------------------------------------------------------------ derivações
    def _derive(self, label: str) -> bytes:
        if len(self.webhook_secret) < 32:
            raise ValueError("SMCLICK_WEBHOOK_SECRET ausente ou curto (mínimo 32 caracteres).")
        return hmac.new(self.webhook_secret.encode(), label.encode(), hashlib.sha256).digest()

    def webhook_path_token(self) -> str:
        return self._derive("smclick-webhook-url-v1").hex()

    def phone_hash(self, phone: Optional[str]) -> Optional[str]:
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        if not digits:
            return None
        return "ph1." + hmac.new(self._derive("smclick-phone-hash-v1"), digits.encode(), hashlib.sha256).hexdigest()

    def problems_for_send(self) -> list:
        """O que impede envio real (vazio = pode)."""
        out = []
        if not self.enabled:
            out.append("SMCLICK_CONNECTOR_ENABLED=false")
        if self.dry_run:
            out.append("SMCLICK_CONNECTOR_DRY_RUN=true")
        for name, value in (
            ("SMCLICK_CONNECTOR_CORE_BASE_URL", self.core_base_url),
            ("SMCLICK_CARE_PLAN_API_KEY", self.core_api_key),
            ("SMCLICK_API_TOKEN", self.smclick_api_token),
            ("SMCLICK_INSTANCE_ID", self.smclick_instance_id),
            ("SMCLICK_WEBHOOK_SECRET", self.webhook_secret),
            ("SMCLICK_CONNECTOR_DATABASE_URL/DATABASE_URL", self.database_url),
        ):
            if not value:
                out.append(f"{name} ausente")
        if self.core_base_url and not self.core_base_url.startswith("https://"):
            out.append("Core precisa ser https")
        if not self.smclick_base_url.startswith("https://"):
            out.append("SM Click precisa ser https")
        return out
