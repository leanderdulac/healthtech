"""Settings via pydantic-settings (12-factor)."""

from __future__ import annotations

from functools import lru_cache
from typing import List

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Ambiente (env: ENVIRONMENT, etc.)
    environment: str = "development"
    # secure = API enxuta | full = monólito (dashboard + WS + phantom/Vertex)
    app_mode: str = "secure"
    app_name: str = "Saúde Responsiva Secure API"
    app_version: str = "1.0.0"

    # Auth
    api_key: str = ""
    admin_api_key: str = ""
    ingest_api_key: str = ""
    read_api_key: str = ""
    # Chave read-only exclusiva do SM Click (escopo wearables:read). Revogável sem afetar a Web.
    smclick_read_api_key: str = ""
    # Lembretes WhatsApp de plano de cuidado (SM Click). Chave SEPARADA da de leitura:
    # escopo whatsapp:care_plan (buscar lembretes devidos e reportar status/relatos).
    smclick_care_plan_api_key: str = ""
    # Chave do BFF da Web para cadastrar planos/consentimento/agendas (escopo care_plan:write).
    care_plan_write_api_key: str = ""
    auth_disabled: bool = False
    secret_salt: str = "default-salt"
    allowed_patient_ids: str = ""

    # CORS
    cors_origins: str = (
        "http://localhost:8000,http://localhost:8080,"
        "http://127.0.0.1:8000,http://127.0.0.1:8080"
    )

    # Rate limiting (slowapi)
    rate_limit_default: str = "120/minute"
    rate_limit_ingest: str = "180/minute"
    rate_limit_batch: str = "30/minute"
    rate_limit_admin: str = "10/minute"
    # Resgate de código de vínculo: por IP, porque o App Paciente compartilha a chave de ingestão.
    rate_limit_link_code_redeem: str = "20/minute"
    # Cloud Run / proxy: só confiar em X-Forwarded-For atrás de proxy confiável.
    link_code_redeem_trust_forwarded_for: bool = True
    link_code_redeem_trusted_proxy_hops: int = 1

    # Telemetria em memória (fallback só sem DATABASE_URL)
    history_max_per_patient: int = 100

    # WhatsApp — planos de cuidado e lembretes de medicação (SM Click).
    # Tudo desligado por padrão. Ligar exige migração 008 aplicada, textos
    # aprovados (decisões Next2U 10/12/2026). Ver docs/integrations/WHATSAPP_CARE_PLAN_SMCLICK.md
    whatsapp_care_plan_enabled: bool = False
    # pull = SM Click busca os devidos; push = o Core chama o SM Click (adaptador).
    whatsapp_care_plan_mode: str = "pull"
    # Push em dry-run nunca chama o provedor; só registra DRY_RUN no log de envios.
    whatsapp_care_plan_dry_run: bool = True
    # Versão dos textos aprovada clinicamente. Vazio = textos ainda propostos → não libera.
    whatsapp_care_plan_templates_approved_version: str = ""
    # Janela de envio no fuso do paciente (padrão conservador, pendente de decisão).
    whatsapp_care_plan_window_start: str = "08:00"
    whatsapp_care_plan_window_end: str = "20:00"
    whatsapp_care_plan_max_per_patient_day: int = 6
    whatsapp_care_plan_lookahead_minutes: int = 15
    whatsapp_care_plan_grace_minutes: int = 60
    whatsapp_care_plan_claim_lease_minutes: int = 10
    # Push: endpoint/token do SM Click (só usados com enabled, mode=push e dry_run=false).
    smclick_push_url: str = ""
    smclick_push_token: str = ""
    smclick_push_timeout_seconds: float = 10.0

    # Postgres operacional (Cloud SQL). Alias: OPERATIONAL_DATABASE_URL.
    database_url: str = ""
    operational_database_url: str = ""

    # RAG clínico (literatura/protocolo público + sintético, citação obrigatória).
    # Desligado por padrão: com False as rotas /api/v1/clinical-rag/* devolvem 404.
    clinical_rag_enabled: bool = False
    # Diretório do corpus. Vazio = data/clinical_rag/corpus do repositório.
    clinical_rag_corpus_dir: str = ""

    @field_validator("environment")
    @classmethod
    def normalize_env(cls, v: str) -> str:
        return (v or "development").strip().lower()

    @field_validator("app_mode")
    @classmethod
    def normalize_mode(cls, v: str) -> str:
        mode = (v or "secure").strip().lower()
        if mode not in {"secure", "full"}:
            return "secure"
        return mode

    @field_validator("whatsapp_care_plan_mode")
    @classmethod
    def normalize_wa_mode(cls, v: str) -> str:
        mode = (v or "pull").strip().lower()
        return mode if mode in {"pull", "push"} else "pull"

    @field_validator("link_code_redeem_trusted_proxy_hops")
    @classmethod
    def clamp_proxy_hops(cls, v: int) -> int:
        try:
            hops = int(v)
        except (TypeError, ValueError):
            return 1
        return max(1, min(hops, 5))

    @property
    def is_production(self) -> bool:
        return self.environment in {"production", "prod", "staging"}

    @property
    def is_full_mode(self) -> bool:
        return self.app_mode == "full"

    @property
    def is_auth_disabled(self) -> bool:
        """AUTH_DISABLED só vale fora de produção."""
        if self.auth_disabled and self.is_production:
            return False
        return self.auth_disabled

    def get_cors_origins(self) -> List[str]:
        raw = (self.cors_origins or "").strip()
        if raw:
            origins = [o.strip() for o in raw.split(",") if o.strip()]
            if self.is_production and origins == ["*"]:
                return []
            return origins
        if self.is_production:
            return []
        return [
            "http://localhost:8000",
            "http://localhost:8080",
            "http://127.0.0.1:8000",
            "http://127.0.0.1:8080",
        ]

    def get_allowed_patients(self) -> set[str]:
        """IDs permitidos para chaves não-admin.

        Distingue wildcard de allow-list ausente — `check_patient_authorization`
        trata `set()` como unset (fail-closed em produção) e `{"*"}` como
        acesso a qualquer patient_id:
        - unset / vazio → `set()`
        - `*` / `ALL` / `all` → `{"*"}`
        - CSV finito → conjunto de IDs
        """
        raw = (self.allowed_patient_ids or "").strip()
        if not raw:
            return set()
        allowed = {p.strip() for p in raw.split(",") if p.strip()}
        if allowed & {"*", "ALL", "all"}:
            return {"*"}
        return allowed


@lru_cache
def get_settings() -> Settings:
    return Settings()
