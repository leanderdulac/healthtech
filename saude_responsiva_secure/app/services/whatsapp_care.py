"""Planos de cuidado e lembretes de medicação via WhatsApp (SM Click).

Regras que este módulo garante (ver docs/integrations/WHATSAPP_CARE_PLAN_SMCLICK.md):

- Ver um paciente não autoriza enviar: cada envio exige seleção ativa do paciente
  na Web, consentimento WhatsApp explícito por paciente/canal/destinatário e
  conteúdo aprovado por profissional.
- Referência de catálogo (ex.: ``001.1``, ``vitals-24``) não é ID de ocorrência.
  Campos de ID oficiais recusam esse formato.
- Uma ocorrência (agenda + horário UTC + destinatário) gera no máximo um registro
  de envio (``dispatch_key`` único). Reenvio, falha ou status repetido nunca criam
  envio, visita ou OS novos. Falha não é reenviada às cegas: vai para a fila humana.
- Relato do paciente é autorrelato: nunca conclui item, plano, visita ou transição;
  "sou o paciente" não prova identidade (``identity_verified`` é sempre falso).
- Encerrar o atendimento no SM Click (SESSION_CLOSED) não resolve nada.
- Quem decide encaminhamento é a enfermeira da sala de operações: relatos de ajuda,
  dúvida, mal-estar, recusa ou número errado viram item de revisão; só a chave
  ``care_plan:write`` (Web) resolve.
- Nada aqui calcula escore ou alerta clínico. Elegibilidade é regra fixa.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

logger = logging.getLogger(__name__)

MIGRATION_NAME = "008_whatsapp_care_plan.sql"
TEMPLATE_VERSION = "wa-care-v1-2026-12-10"
CHANNEL = "WHATSAPP"

PLAN_ORIGINS = frozenset({"PERSONALIZED", "ALERT_AFTER_ACS_VISIT", "HOSPITAL_DISCHARGE", "ACS_ENROLLMENT"})
PLAN_STATUSES = frozenset({"DRAFT", "ACTIVE", "COMPLETED"})
ITEM_STATUSES = frozenset({"PENDING", "IN_PROGRESS", "COMPLETED"})
CARE_TYPES = frozenset(
    {
        "VITALS",
        "GUIDANCE",
        "MEDICATION_ADHERENCE",
        "UBS_APPOINTMENT",
        "ACS_VISIT",
        "PHARMACY_REVIEW",
        "NUTRITION_REVIEW",
        "PERSONALIZED_GUIDANCE",
    }
)
# Tipos que só viram lembrete com evento oficial confirmado (consulta/visita).
CONFIRMED_EVENT_TYPES = frozenset({"UBS_APPOINTMENT", "ACS_VISIT"})
MEDICATION_STATUSES = frozenset({"ACTIVE", "SUSPENDED"})
SELECTION_PRIORITIES = ("POST_DISCHARGE", "STANDARD")
RECIPIENT_ROLES = frozenset({"PATIENT", "CAREGIVER"})
CONTENT_SCOPES = frozenset({"CARE_PLAN", "MEDICATION"})
TARGET_KINDS = frozenset({"CARE_ITEM", "MEDICATION", "POST_DISCHARGE_CHECK"})
SCHEDULE_STATUSES = frozenset({"ACTIVE", "PAUSED", "CANCELLED", "NEEDS_REVIEW"})

# Status do log de envios.
POSITIVE_RANK = {"PENDING": 0, "CLAIMED": 1, "SENT": 2, "DELIVERED": 3, "READ": 4}
TERMINAL_STATUSES = frozenset({"FAILED", "CANCELLED", "EXPIRED", "UNCERTAIN", "DRY_RUN"})
PROVIDER_STATUSES = frozenset({"SENT", "DELIVERED", "READ", "FAILED", "SESSION_CLOSED"})
# Conector SM Click: segundo envio ao mesmo telefone na janela de correlação.
DEFERRED_SAME_RECIPIENT = "deferred_same_recipient"
DEFERRED_RETRY_MINUTES = 15
DEFERRED_MAX_ATTEMPTS = 12
# Meta: corpo do modelo ≤ 1024; o texto fixo + rodapé deixam folga para a lista.
GROUPED_MEDICATION_CONTENT_MAX = 800

# Relatos (códigos fechados, sem texto livre).
REPORT_CODES = frozenset(
    {
        "DONE",
        "NOT_DONE",
        "DONT_KNOW",
        "NEED_HELP",
        "DOUBT",
        "UNWELL",
        "ACCESS_DIFFICULTY",
        "OUT_OF_MEDICATION",
        "HUMAN_REQUESTED",
        "WRONG_NUMBER",
        "REFUSED",
        "OPT_OUT",
        "OTHER",
    }
)
RECORD_ONLY_CODES = frozenset({"DONE", "NOT_DONE", "DONT_KNOW"})
# Interrompem a rotina até a enfermeira decidir (retomável).
PAUSE_CODES = frozenset({"HUMAN_REQUESTED", "UNWELL"})
# Interrompem o canal: precisa de novo consentimento (não retomável por "resolver").
SUSPEND_CODES = frozenset({"WRONG_NUMBER", "REFUSED"})
REVOKE_CODES = frozenset({"OPT_OUT"})
URGENT_REPORT_CODES = frozenset({"UNWELL", "HUMAN_REQUESTED"})

# Retenção mínima (decisão Next2U 10/12/2026).
RETENTION_DAYS_OPERATIONAL = 90
RETENTION_DAYS_PHONE_AFTER_REVOCATION = 30

REPLY_OPTIONS_CARE = [
    {"code": "DONE", "label": "Consegui realizar"},
    {"code": "NOT_DONE", "label": "Não consegui"},
    {"code": "NEED_HELP", "label": "Preciso de ajuda"},
]
REPLY_OPTIONS_MEDICATION = [
    {"code": "DONE", "label": "Já segui"},
    {"code": "NOT_DONE", "label": "Ainda não"},
    {"code": "DOUBT", "label": "Tenho dúvida"},
    {"code": "NEED_HELP", "label": "Preciso de ajuda"},
]
REPLY_OPTIONS_EVENT = [
    {"code": "DONE", "label": "Está tudo certo"},
    {"code": "NEED_HELP", "label": "Preciso de ajuda"},
]

# Brasil não tem horário de verão desde 2019: offsets fixos, sem depender de tzdata.
SUPPORTED_TIMEZONES: Dict[str, int] = {
    "America/Sao_Paulo": -180,
    "America/Bahia": -180,
    "America/Fortaleza": -180,
    "America/Recife": -180,
    "America/Belem": -180,
    "America/Maceio": -180,
    "America/Araguaina": -180,
    "America/Manaus": -240,
    "America/Cuiaba": -240,
    "America/Campo_Grande": -240,
    "America/Porto_Velho": -240,
    "America/Boa_Vista": -240,
    "America/Rio_Branco": -300,
    "America/Noronha": -120,
}

_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{3,128}$")
# 001, 001.1, 012.3.4 → formato de referência de catálogo da matriz/roteiro.
_CATALOG_REF_RE = re.compile(r"^\d{3}(\.\d+)*$")
_PHONE_RE = re.compile(r"^\+[1-9]\d{9,14}$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class CareStoreUnavailable(RuntimeError):
    """Banco ausente ou migração 008 não aplicada."""


class CareValidationError(ValueError):
    """Entrada inválida para as regras do canal (422)."""

    def __init__(self, message: str, reasons: Optional[List[str]] = None):
        super().__init__(message)
        self.reasons = reasons or []


class CareConflict(RuntimeError):
    """Conflito de estado (409)."""


class CareNotFound(LookupError):
    """Registro inexistente ou fora da autorização (404)."""


# --------------------------------------------------------------------------- utils


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_ts(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip().replace(" ", "T")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def validate_official_id(value: Optional[str], field_name: str, *, required: bool = True) -> Optional[str]:
    text_value = (value or "").strip()
    if not text_value:
        if required:
            raise CareValidationError(f"{field_name} é obrigatório.")
        return None
    if _CATALOG_REF_RE.fullmatch(text_value):
        raise CareValidationError(
            f"{field_name}='{text_value}' parece referência de catálogo. "
            "Referência de catálogo não é ID de ocorrência; envie o ID oficial."
        )
    if not _ID_RE.fullmatch(text_value):
        raise CareValidationError(f"{field_name} com formato inválido.")
    return text_value


def tz_offset(tz_name: str) -> timezone:
    minutes = SUPPORTED_TIMEZONES.get(tz_name)
    if minutes is None:
        raise CareValidationError(
            f"Fuso '{tz_name}' não suportado. Use um fuso brasileiro IANA (ex.: America/Sao_Paulo)."
        )
    return timezone(timedelta(minutes=minutes))


def parse_hhmm(value: str) -> time:
    match = _HHMM_RE.fullmatch((value or "").strip())
    if not match:
        raise CareValidationError(f"Horário '{value}' inválido; use HH:MM.")
    return time(int(match.group(1)), int(match.group(2)))


def _crypto():
    from app.security import field_crypto

    return field_crypto


def _seal(value: Optional[str], aad: str) -> Optional[str]:
    if value is None:
        return None
    return _crypto().seal_text(value, aad=aad)


def _open(value: Any, aad: str) -> Optional[str]:
    if value is None:
        return None
    return _crypto().open_text(value, aad=aad)


def _phone_index(phone: str) -> Optional[str]:
    crypto = _crypto()
    if not crypto.is_enabled():
        return None
    return crypto.blind_index(phone, context="wa_care_consents.recipient_phone")


def _mask_phone(phone: Optional[str]) -> str:
    if not phone or len(phone) < 6:
        return "***"
    return f"{phone[:4]}*****{phone[-2:]}"


_PATIENT_AAD = "wa_care.patient_id"


def patient_ref(patient_id: str) -> str:
    """Pseudônimo do paciente nas tabelas do canal (índice cego bi1. quando a R8 está ativa)."""
    crypto = _crypto()
    if not crypto.is_enabled() or crypto.is_blind_index(patient_id):
        return patient_id
    return crypto.blind_index(patient_id, context=_PATIENT_AAD)


def _penc(patient_id: str) -> str:
    return _seal(patient_id, _PATIENT_AAD)


def _pid(row: Dict[str, Any]) -> Optional[str]:
    enc = row.get("patient_id_enc")
    if enc:
        return _open(enc, _PATIENT_AAD)
    return row.get("patient_ref")


def _settings():
    from app.config import get_settings

    return get_settings()


# --------------------------------------------------------------------------- schema


def migration_sql_path() -> Path:
    here = Path(__file__).resolve()
    for candidate in (
        here.parents[2] / "migrations" / MIGRATION_NAME,
        here.parents[1] / "migrations" / MIGRATION_NAME,
        Path.cwd() / "migrations" / MIGRATION_NAME,
        Path.cwd() / "saude_responsiva_secure" / "migrations" / MIGRATION_NAME,
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(MIGRATION_NAME)


def _split_sql(sql: str) -> List[str]:
    statements: List[str] = []
    buf: List[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmt = "\n".join(buf).strip().rstrip(";").strip()
            if stmt:
                statements.append(stmt)
            buf = []
    return statements


def _to_sqlite(stmt: str) -> str:
    out = stmt.replace("TIMESTAMPTZ", "TEXT").replace("BOOLEAN", "INTEGER")
    out = out.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
    out = out.replace("DEFAULT FALSE", "DEFAULT 0")
    return out


def get_engine() -> Optional[Engine]:
    from app.services import durable_readings

    try:
        return durable_readings.get_engine()
    except Exception as exc:  # DurableStoreUnavailable
        raise CareStoreUnavailable(str(exc)) from exc


def _require_engine(engine: Optional[Engine] = None) -> Engine:
    engine = engine or get_engine()
    if engine is None:
        raise CareStoreUnavailable("DATABASE_URL não configurada.")
    return engine


def apply_schema(engine: Optional[Engine] = None, *, confirm: bool = False) -> str:
    """Cria as tabelas da 008. Em Postgres exige ``confirm=True`` (nunca no boot)."""
    engine = _require_engine(engine)
    dialect = (engine.dialect.name or "").lower()
    if dialect != "sqlite" and not confirm:
        raise CareStoreUnavailable(
            "Migração 008 só é aplicada com confirmação explícita "
            "(scripts/apply_whatsapp_care_plan_migration.py)."
        )
    sql = migration_sql_path().read_text(encoding="utf-8")
    with engine.begin() as conn:
        for stmt in _split_sql(sql):
            conn.execute(text(_to_sqlite(stmt) if dialect == "sqlite" else stmt))
    return dialect


def schema_ready(engine: Optional[Engine] = None) -> bool:
    engine = _require_engine(engine)
    dialect = (engine.dialect.name or "").lower()
    try:
        with engine.connect() as conn:
            if dialect == "sqlite":
                row = conn.execute(
                    text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wa_care_review_items'")
                ).fetchone()
            else:
                row = conn.execute(
                    text(
                        "SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema = current_schema() AND table_name = 'wa_care_review_items'"
                    )
                ).fetchone()
    except SQLAlchemyError as exc:
        raise CareStoreUnavailable(str(exc)) from exc
    return row is not None


def require_schema(engine: Optional[Engine] = None) -> Engine:
    engine = _require_engine(engine)
    if not schema_ready(engine):
        raise CareStoreUnavailable("Migração 008 (WhatsApp/plano de cuidado) não aplicada.")
    return engine


def _row(result) -> Optional[Dict[str, Any]]:
    row = result.mappings().fetchone()
    return dict(row) if row else None


def _rows(result) -> List[Dict[str, Any]]:
    return [dict(r) for r in result.mappings().fetchall()]


# --------------------------------------------------------------------------- invalidation


def _has_appointment_columns(conn) -> bool:
    """015 aplicada (colunas de consulta da Central em wa_care_plan_items)."""
    from sqlalchemy import inspect

    try:
        return any(c.get("name") == "event_state" for c in inspect(conn).get_columns("wa_care_plan_items"))
    except Exception:
        return False


def _cancel_open_dispatches(conn, where_sql: str, params: Dict[str, Any], reason: str) -> int:
    """PENDING/CLAIMED → CANCELLED. Envio já feito nunca é 'desfeito'."""
    now = iso(utcnow())
    result = conn.execute(
        text(
            "UPDATE wa_care_dispatches SET status='CANCELLED', status_reason=:reason, "
            "updated_at=:now WHERE status IN ('PENDING','CLAIMED') AND " + where_sql
        ),
        {**params, "reason": reason, "now": now},
    )
    return result.rowcount or 0


def _schedules_to(conn, where_sql: str, params: Dict[str, Any], status: str) -> List[str]:
    rows = _rows(
        conn.execute(
            text(
                "SELECT schedule_id FROM wa_care_schedules WHERE status IN ('ACTIVE','PAUSED') AND "
                + where_sql
            ),
            params,
        )
    )
    ids = [r["schedule_id"] for r in rows]
    for sid in ids:
        conn.execute(
            text("UPDATE wa_care_schedules SET status=:st, updated_at=:now WHERE schedule_id=:sid"),
            {"st": status, "now": iso(utcnow()), "sid": sid},
        )
        _cancel_open_dispatches(conn, "schedule_id = :sid", {"sid": sid}, f"schedule_{status.lower()}")
    return ids


# --------------------------------------------------------------------------- plans


def upsert_plan(data: Dict[str, Any], actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    plan_id = validate_official_id(data.get("care_plan_id"), "care_plan_id")
    patient_id = validate_official_id(data.get("patient_id"), "patient_id")
    origin = data.get("origin")
    status = data.get("status")
    if origin not in PLAN_ORIGINS:
        raise CareValidationError("origin inválida.")
    if status not in PLAN_STATUSES:
        raise CareValidationError("status do plano inválido.")
    hosp = validate_official_id(data.get("hospitalization_id"), "hospitalization_id", required=False)
    trans = validate_official_id(data.get("transition_id"), "transition_id", required=False)
    if origin == "HOSPITAL_DISCHARGE" and not (hosp and trans):
        raise CareValidationError(
            "Plano de alta exige hospitalization_id e transition_id oficiais."
        )
    responsible = validate_official_id(data.get("responsible_professional_id"), "responsible_professional_id")
    tz_name = data.get("timezone") or "America/Sao_Paulo"
    tz_offset(tz_name)
    version = int(data.get("plan_version") or 1)
    pref = patient_ref(patient_id)
    now = iso(utcnow())
    with engine.begin() as conn:
        existing = _row(
            conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id})
        )
        if existing and existing["patient_ref"] != pref:
            raise CareConflict("care_plan_id pertence a outro paciente; Patient 1:N CarePlan não se funde.")
        if existing and version < int(existing["plan_version"]):
            raise CareConflict("Versão do plano mais antiga que a gravada.")
        conn.execute(
            text(
                "INSERT INTO wa_care_plans (care_plan_id, patient_ref, patient_id_enc, origin, status, hospitalization_id, "
                "transition_id, plan_version, responsible_professional_id, timezone, created_by, created_at, updated_at) "
                "VALUES (:id, :pid, :penc, :origin, :status, :hosp, :trans, :ver, :resp, :tz, :actor, :now, :now) "
                "ON CONFLICT (care_plan_id) DO UPDATE SET origin=excluded.origin, status=excluded.status, "
                "hospitalization_id=excluded.hospitalization_id, transition_id=excluded.transition_id, "
                "plan_version=excluded.plan_version, responsible_professional_id=excluded.responsible_professional_id, "
                "timezone=excluded.timezone, updated_at=excluded.updated_at"
            ),
            {
                "id": plan_id,
                "pid": pref,
                "penc": _penc(patient_id),
                "origin": origin,
                "status": status,
                "hosp": hosp,
                "trans": trans,
                "ver": version,
                "resp": responsible,
                "tz": tz_name,
                "actor": actor,
                "now": now,
            },
        )
        if status != "ACTIVE":
            # Rascunho não gera lembrete; concluído deixa de gerar cobrança.
            _cancel_open_dispatches(
                conn,
                "schedule_id IN (SELECT schedule_id FROM wa_care_schedules WHERE care_plan_id=:id)",
                {"id": plan_id},
                f"plan_{status.lower()}",
            )
        row = _row(conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id}))
    return _plan_out(row)


def _plan_out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "care_plan_id": row["care_plan_id"],
        "patient_id": _pid(row),
        "origin": row["origin"],
        "status": row["status"],
        "hospitalization_id": row["hospitalization_id"],
        "transition_id": row["transition_id"],
        "plan_version": int(row["plan_version"]),
        "responsible_professional_id": row["responsible_professional_id"],
        "timezone": row["timezone"],
    }


_LINK_RE = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|br|net|org|io|ly)\b)", re.IGNORECASE)


def _guard_patient_text(value: Any, field_name: str, max_len: int) -> Optional[str]:
    """Texto que vai ao paciente: curto, sem link (antiphishing), sem quebra de linha."""
    if not isinstance(value, str) or not value.strip():
        return None
    text_value = " ".join(value.split())
    if len(text_value) > max_len:
        raise CareValidationError(f"{field_name} passa de {max_len} caracteres; mensagens devem ser curtas.")
    if _LINK_RE.search(text_value):
        raise CareValidationError(f"{field_name} não pode conter link ou endereço de site.")
    return text_value


def _get_plan(conn, plan_id: str) -> Dict[str, Any]:
    row = _row(conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id}))
    if not row:
        raise CareNotFound("Plano não encontrado.")
    return row


def upsert_item(plan_id: str, item_id: str, data: Dict[str, Any], actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    plan_id = validate_official_id(plan_id, "care_plan_id")
    item_id = validate_official_id(item_id, "care_plan_item_id")
    care_type = data.get("care_type")
    status = data.get("status")
    if care_type not in CARE_TYPES:
        raise CareValidationError("care_type inválido.")
    if status not in ITEM_STATUSES:
        raise CareValidationError("status do item inválido.")
    catalog_ref = (data.get("catalog_ref") or "").strip() or None
    content = _guard_patient_text(data.get("patient_content"), "patient_content", 300)
    approved_by = validate_official_id(data.get("content_approved_by"), "content_approved_by", required=False)
    event_id = validate_official_id(data.get("official_event_id"), "official_event_id", required=False)
    event_confirmed_at = parse_ts(data.get("event_confirmed_at"))
    event_when = (data.get("event_when_text") or "").strip() or None
    try:
        event_scheduled_at = parse_ts(data.get("event_scheduled_at"))
    except ValueError as exc:
        raise CareValidationError("event_scheduled_at inválido (ISO 8601 com fuso).") from exc
    now = utcnow()
    aad = f"wa_care_plan_items.patient_content:{item_id}"
    when_aad = f"wa_care_plan_items.event_when:{item_id}"
    with engine.begin() as conn:
        _get_plan(conn, plan_id)
        existing = _row(
            conn.execute(text("SELECT * FROM wa_care_plan_items WHERE care_plan_item_id=:id"), {"id": item_id})
        )
        if existing and existing["care_plan_id"] != plan_id:
            raise CareConflict("care_plan_item_id pertence a outro plano.")
        version = 1
        content_changed = False
        if existing:
            version = int(existing["content_version"])
            old_content = _open(existing["patient_content_enc"], aad)
            if old_content != content:
                version += 1
                content_changed = True
        conn.execute(
            text(
                "INSERT INTO wa_care_plan_items (care_plan_item_id, care_plan_id, care_type, catalog_ref, status, "
                "patient_content_enc, content_version, content_approved_by, content_approved_at, official_event_id, "
                "event_confirmed_at, event_when_enc, updated_at) VALUES (:id, :plan, :type, :cat, :status, :content, "
                ":ver, :appr, :appr_at, :ev, :ev_at, :ev_when, :now) ON CONFLICT (care_plan_item_id) DO UPDATE SET "
                "care_type=excluded.care_type, catalog_ref=excluded.catalog_ref, status=excluded.status, "
                "patient_content_enc=excluded.patient_content_enc, content_version=excluded.content_version, "
                "content_approved_by=excluded.content_approved_by, content_approved_at=excluded.content_approved_at, "
                "official_event_id=excluded.official_event_id, event_confirmed_at=excluded.event_confirmed_at, "
                "event_when_enc=excluded.event_when_enc, updated_at=excluded.updated_at"
            ),
            {
                "id": item_id,
                "plan": plan_id,
                "type": care_type,
                "cat": catalog_ref,
                "status": status,
                "content": _seal(content, aad),
                "ver": version,
                # Aprovação vale para o conteúdo enviado nesta mesma chamada.
                "appr": approved_by if content else None,
                "appr_at": iso(now) if (content and approved_by) else None,
                "ev": event_id,
                "ev_at": iso(event_confirmed_at),
                "ev_when": _seal(event_when, f"wa_care_plan_items.event_when:{item_id}"),
                "now": iso(now),
            },
        )
        event_changed = False
        if existing:
            old_scheduled = parse_ts(existing.get("event_scheduled_at"))
            event_changed = (
                existing["official_event_id"] != event_id
                or _open(existing["event_when_enc"], when_aad) != event_when
                or ("event_scheduled_at" in existing and old_scheduled != event_scheduled_at)
            )
        if "event_scheduled_at" in (existing or {}) or (not existing and _has_appointment_columns(conn)):
            # 015 aplicada: a data/hora exata acompanha o PUT (ausente = sem horário exato).
            conn.execute(
                text("UPDATE wa_care_plan_items SET event_scheduled_at=:at WHERE care_plan_item_id=:id"),
                {"at": iso(event_scheduled_at), "id": item_id},
            )
        where = (
            "schedule_id IN (SELECT schedule_id FROM wa_care_schedules "
            "WHERE target_kind='CARE_ITEM' AND target_id=:id)"
        )
        if status == "COMPLETED":
            _cancel_open_dispatches(conn, where, {"id": item_id}, "item_completed")
        elif content_changed:
            _cancel_open_dispatches(conn, where, {"id": item_id}, "content_changed")
        elif event_changed:
            # Consulta remarcada/trocada: nenhum lembrete já gerado com a data antiga sai.
            _cancel_open_dispatches(conn, where, {"id": item_id}, "event_changed")
    return {"care_plan_item_id": item_id, "care_plan_id": plan_id, "content_version": version, "status": status}


def upsert_medication(
    plan_id: str, entry_id: str, data: Dict[str, Any], actor: str, engine: Optional[Engine] = None
) -> Dict[str, Any]:
    engine = require_schema(engine)
    plan_id = validate_official_id(plan_id, "care_plan_id")
    entry_id = validate_official_id(entry_id, "medication_entry_id")
    official_ref = validate_official_id(data.get("official_orientation_ref"), "official_orientation_ref")
    status = data.get("status")
    if status not in MEDICATION_STATUSES:
        raise CareValidationError("status da medicação inválido.")
    instruction = _guard_patient_text(data.get("instruction_text"), "instruction_text", 200)
    source = (data.get("source") or "").strip()
    if not source:
        raise CareValidationError("source (origem da orientação) é obrigatório.")
    reconciled_by = validate_official_id(data.get("reconciled_by"), "reconciled_by", required=False)
    reconciled_at = parse_ts(data.get("reconciled_at"))
    valid_from = parse_ts(data.get("valid_from"))
    valid_until = parse_ts(data.get("valid_until"))
    as_needed = bool(data.get("as_needed", False))
    aad = f"wa_care_medications.instruction:{entry_id}"
    with engine.begin() as conn:
        _get_plan(conn, plan_id)
        existing = _row(
            conn.execute(text("SELECT * FROM wa_care_medications WHERE medication_entry_id=:id"), {"id": entry_id})
        )
        if existing and existing["care_plan_id"] != plan_id:
            raise CareConflict("medication_entry_id pertence a outro plano.")
        version = 1
        changed = False
        if existing:
            version = int(existing["instruction_version"])
            if _open(existing["instruction_enc"], aad) != instruction or bool(existing["as_needed"]) != as_needed:
                version += 1
                changed = True
        conn.execute(
            text(
                "INSERT INTO wa_care_medications (medication_entry_id, care_plan_id, official_orientation_ref, "
                "instruction_enc, instruction_version, as_needed, source, reconciled_by, reconciled_at, valid_from, "
                "valid_until, status, updated_at) VALUES (:id, :plan, :ref, :ins, :ver, :prn, :src, :rb, :ra, :vf, :vu, "
                ":status, :now) ON CONFLICT (medication_entry_id) DO UPDATE SET official_orientation_ref=excluded.official_orientation_ref, "
                "instruction_enc=excluded.instruction_enc, instruction_version=excluded.instruction_version, "
                "as_needed=excluded.as_needed, source=excluded.source, reconciled_by=excluded.reconciled_by, "
                "reconciled_at=excluded.reconciled_at, valid_from=excluded.valid_from, valid_until=excluded.valid_until, "
                "status=excluded.status, updated_at=excluded.updated_at"
            ),
            {
                "id": entry_id,
                "plan": plan_id,
                "ref": official_ref,
                "ins": _seal(instruction, aad),
                "ver": version,
                "prn": as_needed,
                "src": source,
                "rb": reconciled_by,
                "ra": iso(reconciled_at),
                "vf": iso(valid_from),
                "vu": iso(valid_until),
                "status": status,
                "now": iso(utcnow()),
            },
        )
        affected: List[str] = []
        where = "target_kind='MEDICATION' AND target_id=:id"
        if status == "SUSPENDED":
            # Suspender mensagens não é orientar suspender o remédio.
            affected = _schedules_to(conn, where, {"id": entry_id}, "CANCELLED")
        elif changed:
            affected = _schedules_to(conn, where, {"id": entry_id}, "NEEDS_REVIEW")
    return {
        "medication_entry_id": entry_id,
        "care_plan_id": plan_id,
        "instruction_version": version,
        "status": status,
        "schedules_invalidated": affected,
    }


# --------------------------------------------------------------------------- selection & consent


def select_patient(data: Dict[str, Any], actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    patient_id = validate_official_id(data.get("patient_id"), "patient_id")
    priority = data.get("priority") or "STANDARD"
    if priority not in SELECTION_PRIORITIES:
        raise CareValidationError("priority inválida (POST_DISCHARGE ou STANDARD).")
    hosp = validate_official_id(data.get("hospitalization_id"), "hospitalization_id", required=False)
    trans = validate_official_id(data.get("transition_id"), "transition_id", required=False)
    if priority == "POST_DISCHARGE" and not (hosp and trans):
        raise CareValidationError("Seleção pós-alta exige hospitalization_id e transition_id oficiais.")
    selected_by = validate_official_id(data.get("selected_by"), "selected_by")
    pref = patient_ref(patient_id)
    with engine.begin() as conn:
        active = _row(
            conn.execute(
                text("SELECT * FROM wa_care_selections WHERE patient_ref=:pid AND status='ACTIVE'"),
                {"pid": pref},
            )
        )
        if active:
            raise CareConflict("Paciente já está selecionado; encerre a seleção atual antes de trocar.")
        sid = new_id("sel")
        conn.execute(
            text(
                "INSERT INTO wa_care_selections (selection_id, patient_ref, patient_id_enc, priority, hospitalization_id, "
                "transition_id, status, selected_by, selected_at) VALUES (:sid, :pid, :penc, :pr, :h, :t, 'ACTIVE', :by, :now)"
            ),
            {"sid": sid, "pid": pref, "penc": _penc(patient_id), "pr": priority, "h": hosp, "t": trans, "by": selected_by, "now": iso(utcnow())},
        )
    return {"selection_id": sid, "patient_id": patient_id, "priority": priority, "status": "ACTIVE"}


def end_selection(selection_id: str, actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    with engine.begin() as conn:
        row = _row(conn.execute(text("SELECT * FROM wa_care_selections WHERE selection_id=:id"), {"id": selection_id}))
        if not row:
            raise CareNotFound("Seleção não encontrada.")
        conn.execute(
            text("UPDATE wa_care_selections SET status='ENDED', ended_at=:now WHERE selection_id=:id"),
            {"id": selection_id, "now": iso(utcnow())},
        )
        _cancel_open_dispatches(conn, "patient_ref=:pid", {"pid": row["patient_ref"]}, "selection_ended")
    return {"selection_id": selection_id, "status": "ENDED"}


def grant_consent(data: Dict[str, Any], actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    patient_id = validate_official_id(data.get("patient_id"), "patient_id")
    role = data.get("recipient_role")
    if role not in RECIPIENT_ROLES:
        raise CareValidationError("recipient_role inválido (PATIENT ou CAREGIVER).")
    phone = (data.get("recipient_phone_e164") or "").strip()
    if not _PHONE_RE.fullmatch(phone):
        raise CareValidationError("recipient_phone_e164 deve estar em E.164 (ex.: +5511999999999).")
    scopes = sorted({s for s in (data.get("content_scopes") or [])})
    if not scopes or not set(scopes) <= CONTENT_SCOPES:
        raise CareValidationError("content_scopes deve conter CARE_PLAN e/ou MEDICATION.")
    evidence = (data.get("consent_evidence") or "").strip()
    if len(evidence) < 5:
        raise CareValidationError("consent_evidence (como o opt-in foi colhido) é obrigatório.")
    verified_by = validate_official_id(data.get("identity_verified_by"), "identity_verified_by")
    method = (data.get("identity_verification_method") or "").strip()
    if len(method) < 5:
        raise CareValidationError(
            "identity_verification_method é obrigatório: dizer o nome ou 'sou o paciente' não prova identidade."
        )
    authorized_name = (data.get("authorized_patient_name") or "").strip() or None
    if role == "CAREGIVER" and not authorized_name:
        raise CareValidationError("Cuidador exige authorized_patient_name (nome autorizado para a mensagem).")
    consent_id = new_id("cons")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO wa_care_consents (consent_id, patient_ref, channel, recipient_role, recipient_phone_enc, "
                "recipient_phone_index, authorized_patient_name_enc, content_scopes, status, consent_evidence, "
                "identity_verified_by, identity_verification_method, recorded_by, granted_at, updated_at) VALUES "
                "(:id, :pid, :ch, :role, :phone, :pidx, :name, :scopes, 'GRANTED', :ev, :vb, :vm, :rb, :now, :now)"
            ),
            {
                "id": consent_id,
                "pid": patient_ref(patient_id),
                "ch": CHANNEL,
                "role": role,
                "phone": _seal(phone, f"wa_care_consents.recipient_phone:{consent_id}"),
                "pidx": _phone_index(phone),
                "name": _seal(authorized_name, f"wa_care_consents.authorized_name:{consent_id}"),
                "scopes": ",".join(scopes),
                "ev": evidence,
                "vb": verified_by,
                "vm": method,
                "rb": actor,
                "now": iso(utcnow()),
            },
        )
    return {
        "consent_id": consent_id,
        "patient_id": patient_id,
        "channel": CHANNEL,
        "recipient_role": role,
        "recipient_phone_masked": _mask_phone(phone),
        "content_scopes": scopes,
        "status": "GRANTED",
    }


def _set_consent_status(conn, consent_id: str, status: str, reason: str) -> None:
    conn.execute(
        text("UPDATE wa_care_consents SET status=:st, status_reason=:r, updated_at=:now WHERE consent_id=:id"),
        {"st": status, "r": reason, "now": iso(utcnow()), "id": consent_id},
    )
    _cancel_open_dispatches(conn, "consent_id=:cid", {"cid": consent_id}, f"consent_{status.lower()}")


def revoke_consent(consent_id: str, reason: str, actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    with engine.begin() as conn:
        row = _row(conn.execute(text("SELECT * FROM wa_care_consents WHERE consent_id=:id"), {"id": consent_id}))
        if not row:
            raise CareNotFound("Consentimento não encontrado.")
        _set_consent_status(conn, consent_id, "REVOKED", reason or f"revogado por {actor}")
    return {"consent_id": consent_id, "status": "REVOKED"}


# --------------------------------------------------------------------------- schedules & eligibility


@dataclass
class Eligibility:
    ok: bool
    reasons: List[str] = field(default_factory=list)
    message_kind: Optional[str] = None
    content: Optional[str] = None
    content_version: Optional[str] = None
    event_when: Optional[str] = None
    scope: Optional[str] = None
    reply_options: List[Dict[str, str]] = field(default_factory=list)


def _active_selection(conn, pref: str) -> Optional[Dict[str, Any]]:
    return _row(
        conn.execute(
            text("SELECT * FROM wa_care_selections WHERE patient_ref=:pid AND status='ACTIVE'"),
            {"pid": pref},
        )
    )


def _target_eligibility(conn, plan: Dict[str, Any], kind: str, target_id: str, at: datetime) -> Eligibility:
    reasons: List[str] = []
    if plan["status"] != "ACTIVE":
        reasons.append(f"plano {plan['status']} (só plano ATIVO gera lembrete)")
    if kind == "CARE_ITEM":
        item = _row(
            conn.execute(
                text("SELECT * FROM wa_care_plan_items WHERE care_plan_item_id=:id AND care_plan_id=:plan"),
                {"id": target_id, "plan": plan["care_plan_id"]},
            )
        )
        if not item:
            return Eligibility(False, reasons + ["item não pertence ao plano"])
        content = _open(item["patient_content_enc"], f"wa_care_plan_items.patient_content:{target_id}")
        if item["status"] == "COMPLETED":
            reasons.append("item concluído")
        if not content:
            reasons.append("sem conteúdo redigido para o paciente")
        if not (item["content_approved_by"] and item["content_approved_at"]):
            reasons.append("conteúdo sem aprovação profissional")
        event_when = None
        kind_out = "CARE_ITEM"
        options = REPLY_OPTIONS_CARE
        if item["care_type"] in CONFIRMED_EVENT_TYPES:
            kind_out = "CONFIRMED_EVENT"
            options = REPLY_OPTIONS_EVENT
            event_when = _open(item["event_when_enc"], f"wa_care_plan_items.event_when:{target_id}")
            if not (item["official_event_id"] and item["event_confirmed_at"] and event_when):
                reasons.append("consulta/visita sem confirmação oficial (necessidade não é agendamento)")
            # 015 (Central como fonte oficial): consulta cancelada ou já ocorrida não gera lembrete.
            if item.get("event_state") == "CANCELLED":
                reasons.append("consulta/visita cancelada")
            event_at = parse_ts(item.get("event_scheduled_at"))
            if event_at and at >= event_at:
                reasons.append("consulta/visita já ocorreu (sem lembrete depois do horário)")
        return Eligibility(
            not reasons,
            reasons,
            kind_out,
            content,
            f"item:{target_id}:v{item['content_version']}",
            event_when,
            "CARE_PLAN",
            options,
        )
    if kind == "MEDICATION":
        med = _row(
            conn.execute(
                text("SELECT * FROM wa_care_medications WHERE medication_entry_id=:id AND care_plan_id=:plan"),
                {"id": target_id, "plan": plan["care_plan_id"]},
            )
        )
        if not med:
            return Eligibility(False, reasons + ["medicação não pertence ao plano"])
        instruction = _open(med["instruction_enc"], f"wa_care_medications.instruction:{target_id}")
        if med["status"] != "ACTIVE":
            reasons.append("orientação medicamentosa suspensa")
        if not instruction:
            reasons.append("sem instrução literal aprovada")
        if bool(med["as_needed"]):
            reasons.append("dose 'se necessário' não gera lembrete de horário")
        if not (med["reconciled_by"] and med["reconciled_at"]):
            reasons.append("conciliação medicamentosa pendente")
        valid_from = parse_ts(med["valid_from"])
        valid_until = parse_ts(med["valid_until"])
        if not valid_from:
            reasons.append("vigência sem início definido")
        elif at < valid_from:
            reasons.append("fora da vigência (ainda não começou)")
        if valid_until and at > valid_until:
            reasons.append("fora da vigência (encerrada)")
        return Eligibility(
            not reasons,
            reasons,
            "MEDICATION_DOSE",
            instruction,
            f"med:{target_id}:v{med['instruction_version']}",
            None,
            "MEDICATION",
            REPLY_OPTIONS_MEDICATION,
        )
    if kind == "POST_DISCHARGE_CHECK":
        if plan["origin"] != "HOSPITAL_DISCHARGE":
            reasons.append("acompanhamento pós-alta só em plano de alta")
        if target_id != plan["care_plan_id"]:
            reasons.append("target_id do acompanhamento pós-alta deve ser o próprio care_plan_id")
        return Eligibility(
            not reasons,
            reasons,
            "POST_DISCHARGE_FOLLOWUP",
            None,
            f"plan:{plan['care_plan_id']}:v{plan['plan_version']}",
            None,
            "CARE_PLAN",
            REPLY_OPTIONS_CARE,
        )
    return Eligibility(False, ["target_kind inválido"])


def _window(settings) -> Tuple[time, time]:
    return parse_hhmm(settings.whatsapp_care_plan_window_start), parse_hhmm(settings.whatsapp_care_plan_window_end)


def _split_csv(value: Any) -> List[str]:
    return [part for part in str(value or "").split(",") if part]


def max_distinct_reminder_times_per_day(
    schedules: List[Dict[str, Any]],
    *,
    extra_times: Optional[List[Any]] = None,
    extra_days: Optional[List[int]] = None,
) -> int:
    """Pico de horários distintos em um mesmo dia da semana (1=segunda … 7=domingo).

    Várias medicações no mesmo HH:MM contam como um único horário naquele dia.
    """
    extra_hhmm = []
    for item in extra_times or []:
        if hasattr(item, "strftime"):
            extra_hhmm.append(item.strftime("%H:%M"))
        else:
            extra_hhmm.append(str(item))
    extra_dayset = {int(d) for d in (extra_days or [])}
    peak = 0
    for day in range(1, 8):
        times = set()
        for sched in schedules:
            days = {int(d) for d in _split_csv(sched.get("days_of_week"))}
            if day in days:
                times.update(_split_csv(sched.get("local_times")))
        if extra_hhmm and day in extra_dayset:
            times.update(extra_hhmm)
        peak = max(peak, len(times))
    return peak


def combine_medication_contents(parts: List[str]) -> str:
    """Lista estável das instruções já aprovadas, no mesmo campo ``conteudo`` do modelo."""
    cleaned: List[str] = []
    seen = set()
    for part in parts:
        text_value = " ".join(str(part or "").rstrip(". ").split())
        if not text_value or text_value in seen:
            continue
        seen.add(text_value)
        cleaned.append(text_value)
    if not cleaned:
        return ""
    joined = "; ".join(cleaned)
    if len(joined) <= GROUPED_MEDICATION_CONTENT_MAX:
        return joined
    kept: List[str] = []
    for item in cleaned:
        candidate = "; ".join(kept + [item])
        remaining = len(cleaned) - len(kept) - 1
        suffix = f"; e mais {remaining}" if remaining else ""
        if len(candidate) + len(suffix) > GROUPED_MEDICATION_CONTENT_MAX:
            break
        kept.append(item)
    leftover = len(cleaned) - len(kept)
    if leftover:
        return "; ".join(kept + [f"e mais {leftover}"]) if kept else cleaned[0][:GROUPED_MEDICATION_CONTENT_MAX]
    return "; ".join(kept)


def grouped_medication_dispatch_key(pref: str, occurrence: datetime, consent_id: str) -> str:
    raw = f"MEDICATION_SLOT|{pref}|{iso(occurrence)}|{consent_id}"
    return "wa1." + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_schedule(data: Dict[str, Any], actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    settings = _settings()
    patient_id = validate_official_id(data.get("patient_id"), "patient_id")
    plan_id = validate_official_id(data.get("care_plan_id"), "care_plan_id")
    kind = data.get("target_kind")
    if kind not in TARGET_KINDS:
        raise CareValidationError("target_kind inválido.")
    target_id = validate_official_id(data.get("target_id"), "target_id")
    created_by = validate_official_id(data.get("created_by"), "created_by")
    raw_times = data.get("local_times") or []
    if not raw_times:
        raise CareValidationError("local_times é obrigatório: a equipe define os horários; nada é inferido.")
    times = sorted({parse_hhmm(t) for t in raw_times})
    start, end = _window(settings)
    outside = [t.strftime("%H:%M") for t in times if not (start <= t <= end)]
    if outside:
        raise CareValidationError(
            f"Horários fora da janela de envio {start:%H:%M}–{end:%H:%M}: {', '.join(outside)}."
        )
    days = sorted({int(d) for d in (data.get("days_of_week") or [1, 2, 3, 4, 5, 6, 7])})
    if not days or any(d < 1 or d > 7 for d in days):
        raise CareValidationError("days_of_week usa 1 (segunda) a 7 (domingo).")
    valid_from = parse_ts(data.get("valid_from"))
    if not valid_from:
        raise CareValidationError("valid_from é obrigatório.")
    valid_until = parse_ts(data.get("valid_until"))
    if valid_until and valid_until <= valid_from:
        raise CareValidationError("valid_until deve ser posterior a valid_from.")
    now = utcnow()
    pref = patient_ref(patient_id)
    with engine.begin() as conn:
        if not _active_selection(conn, pref):
            raise CareValidationError("Paciente não está selecionado para o canal WhatsApp na Web.")
        plan = _get_plan(conn, plan_id)
        if plan["patient_ref"] != pref:
            raise CareValidationError("Plano não pertence ao paciente.")
        tz_name = data.get("timezone") or plan["timezone"]
        tz_offset(tz_name)
        elig = _target_eligibility(conn, plan, kind, target_id, max(now, valid_from))
        if not elig.ok:
            raise CareValidationError("Alvo ainda não pode gerar lembrete.", elig.reasons)
        active = _rows(
            conn.execute(
                text("SELECT * FROM wa_care_schedules WHERE patient_ref=:pid AND status='ACTIVE'"),
                {"pid": pref},
            )
        )
        per_day = max_distinct_reminder_times_per_day(active, extra_times=times, extra_days=days)
        if per_day > int(settings.whatsapp_care_plan_max_per_patient_day):
            raise CareValidationError(
                f"Limite conservador de {settings.whatsapp_care_plan_max_per_patient_day} horários/dia por paciente excedido."
            )
        for sched in active:
            if sched["target_kind"] == kind and sched["target_id"] == target_id:
                raise CareConflict("Já existe agenda ativa para este alvo; pause/cancele antes de criar outra.")
        if kind == "MEDICATION":
            med = _row(
                conn.execute(text("SELECT * FROM wa_care_medications WHERE medication_entry_id=:id"), {"id": target_id})
            )
            for sched in active:
                if sched["target_kind"] != "MEDICATION":
                    continue
                other = _row(
                    conn.execute(
                        text("SELECT * FROM wa_care_medications WHERE medication_entry_id=:id"),
                        {"id": sched["target_id"]},
                    )
                )
                if other and other["official_orientation_ref"] == med["official_orientation_ref"]:
                    raise CareConflict(
                        "Outra agenda ativa usa a mesma orientação oficial (possível duplicidade entre planos). "
                        "Revisão da equipe necessária; o bot não prioriza instruções."
                    )
        sid = new_id("sch")
        conn.execute(
            text(
                "INSERT INTO wa_care_schedules (schedule_id, patient_ref, care_plan_id, target_kind, target_id, local_times, "
                "days_of_week, timezone, valid_from, valid_until, status, created_by, created_at, updated_at) VALUES "
                "(:sid, :pid, :plan, :kind, :tid, :times, :days, :tz, :vf, :vu, 'ACTIVE', :by, :now, :now)"
            ),
            {
                "sid": sid,
                "pid": pref,
                "plan": plan_id,
                "kind": kind,
                "tid": target_id,
                "times": ",".join(t.strftime("%H:%M") for t in times),
                "days": ",".join(str(d) for d in days),
                "tz": tz_name,
                "vf": iso(valid_from),
                "vu": iso(valid_until),
                "by": created_by,
                "now": iso(now),
            },
        )
    return {
        "schedule_id": sid,
        "patient_id": patient_id,
        "care_plan_id": plan_id,
        "target_kind": kind,
        "target_id": target_id,
        "local_times": [t.strftime("%H:%M") for t in times],
        "days_of_week": days,
        "timezone": tz_name,
        "status": "ACTIVE",
    }


def set_schedule_status(schedule_id: str, status: str, actor: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    if status not in {"ACTIVE", "PAUSED", "CANCELLED"}:
        raise CareValidationError("status inválido.")
    engine = require_schema(engine)
    with engine.begin() as conn:
        row = _row(conn.execute(text("SELECT * FROM wa_care_schedules WHERE schedule_id=:id"), {"id": schedule_id}))
        if not row:
            raise CareNotFound("Agenda não encontrada.")
        if row["status"] == "CANCELLED":
            raise CareConflict("Agenda cancelada não volta; crie uma nova.")
        if status == "ACTIVE" and row["status"] == "NEEDS_REVIEW":
            plan = _get_plan(conn, row["care_plan_id"])
            elig = _target_eligibility(conn, plan, row["target_kind"], row["target_id"], utcnow())
            if not elig.ok:
                raise CareValidationError("Alvo ainda não pode gerar lembrete.", elig.reasons)
        conn.execute(
            text("UPDATE wa_care_schedules SET status=:st, updated_at=:now WHERE schedule_id=:id"),
            {"st": status, "now": iso(utcnow()), "id": schedule_id},
        )
        if status != "ACTIVE":
            _cancel_open_dispatches(conn, "schedule_id=:id", {"id": schedule_id}, f"schedule_{status.lower()}")
    return {"schedule_id": schedule_id, "status": status}


# --------------------------------------------------------------------------- rendering
# Textos decididos pela equipe Next2U em 10/12/2026 (wa-care-v1). Curtos, sem
# diagnóstico e sem conduta clínica. Todo texto identifica a Next2U, lembra que o
# canal não atende emergência (SAMU 192 / pronto-socorro) e ensina o opt-out (SAIR).

FOOTER = " Emergência: ligue 192 (SAMU) ou vá ao pronto-socorro. Para não receber mais, responda SAIR."

_TEMPLATES = {
    ("WELCOME", "PATIENT"): (
        "Next2U: olá! Com a sua autorização, sua equipe de saúde vai enviar por aqui "
        "lembretes do seu plano de cuidado. Este canal não atende emergências."
    ),
    ("WELCOME", "CAREGIVER"): (
        "Next2U: olá! Com a sua autorização, a equipe de saúde de {name} vai enviar por aqui "
        "lembretes do plano de cuidado. Este canal não atende emergências."
    ),
    ("CARE_ITEM", "PATIENT"): (
        "Next2U: lembrete do cuidado combinado com sua equipe: {content}. "
        "Conseguiu fazer ou precisa de ajuda?"
    ),
    ("CARE_ITEM", "CAREGIVER"): (
        "Next2U: lembrete do cuidado combinado para {name}: {content}. "
        "A pessoa conseguiu fazer ou precisa de ajuda?"
    ),
    ("MEDICATION_DOSE", "PATIENT"): (
        "Next2U: lembrete do horário registrado pela sua equipe: {content}. "
        "Já seguiu essa orientação ou tem alguma dúvida?"
    ),
    ("MEDICATION_DOSE", "CAREGIVER"): (
        "Next2U: lembrete do horário registrado pela equipe para {name}: {content}. "
        "A orientação já foi seguida ou há alguma dúvida?"
    ),
    ("CONFIRMED_EVENT", "PATIENT"): "Next2U: lembrete: {content} em {event_when}. Precisa de ajuda com essa programação?",
    ("CONFIRMED_EVENT", "CAREGIVER"): (
        "Next2U: lembrete para {name}: {content} em {event_when}. Precisa de ajuda com essa programação?"
    ),
    ("POST_DISCHARGE_FOLLOWUP", "PATIENT"): (
        "Next2U: sobre as orientações recebidas na alta, você tem alguma dificuldade para "
        "seguir os cuidados combinados com sua equipe?"
    ),
    ("POST_DISCHARGE_FOLLOWUP", "CAREGIVER"): (
        "Next2U: sobre as orientações recebidas na alta de {name}, há alguma dificuldade para "
        "seguir os cuidados combinados com a equipe?"
    ),
}

URGENCY_TEXT = (
    "Next2U: se for uma emergência, ligue agora para o SAMU (192) ou vá ao pronto-socorro "
    "mais próximo. Sua equipe de saúde foi avisada."
)
REPLY_TEXTS = {
    "DONE": "Next2U: obrigado, sua resposta foi registrada.",
    "NOT_DONE": "Next2U: obrigado, sua resposta foi registrada.",
    "DONT_KNOW": "Next2U: obrigado, sua resposta foi registrada.",
    "DOUBT": (
        "Next2U: essa dúvida precisa ser avaliada pela sua equipe de saúde, que foi avisada. "
        "Não posso orientar mudança de remédio por aqui."
    ),
    "NEED_HELP": "Next2U: avisamos sua equipe de saúde. Se for uma emergência, ligue 192 (SAMU) ou vá ao pronto-socorro.",
    "ACCESS_DIFFICULTY": "Next2U: avisamos sua equipe de saúde. Se for uma emergência, ligue 192 (SAMU) ou vá ao pronto-socorro.",
    "OUT_OF_MEDICATION": "Next2U: avisamos sua equipe de saúde. Se for uma emergência, ligue 192 (SAMU) ou vá ao pronto-socorro.",
    "OTHER": "Next2U: avisamos sua equipe de saúde. Se for uma emergência, ligue 192 (SAMU) ou vá ao pronto-socorro.",
    "UNWELL": URGENCY_TEXT,
    "HUMAN_REQUESTED": URGENCY_TEXT,
    "WRONG_NUMBER": "Next2U: obrigado por avisar. Não enviaremos mais mensagens para este número.",
    "REFUSED": "Next2U: tudo bem. Não enviaremos mais mensagens para este número.",
    "OPT_OUT": "Next2U: pronto, você não vai mais receber lembretes por aqui. Para voltar, fale com sua equipe de saúde.",
}
DOUBT_REPLY_TEXT = REPLY_TEXTS["DOUBT"]

# Palavras que o SM Click deve mapear para OPT_OUT (o Core também aceita em `keyword`).
OPT_OUT_KEYWORDS = frozenset({"SAIR", "PARAR", "STOP", "CANCELAR", "DESCADASTRAR"})

META_TEMPLATE_LANGUAGE = "pt_BR"
META_TEMPLATE_CATEGORY = "UTILITY"


def meta_template_name(kind: str, role: str) -> str:
    return f"next2u_{kind.lower()}_{role.lower()}_v1"


def normalize_keyword(value: Optional[str]) -> Optional[str]:
    import unicodedata

    if not value:
        return None
    text_value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    text_value = re.sub(r"[^A-Za-z]", "", text_value).upper()
    return text_value or None


def render_message(kind: str, role: str, *, content: Optional[str], name: Optional[str], event_when: Optional[str]) -> str:
    template = _TEMPLATES[(kind, role)]
    return template.format(
        content=(content or "").rstrip(". "),
        name=name or "",
        event_when=event_when or "",
    ) + FOOTER


def meta_template(kind: str, role: str, *, content: Optional[str], name: Optional[str], event_when: Optional[str]) -> Dict[str, Any]:
    template = _TEMPLATES[(kind, role)]
    variables: Dict[str, str] = {}
    if "{name}" in template:
        variables["nome"] = name or ""
    if "{content}" in template:
        variables["conteudo"] = (content or "").rstrip(". ")
    if "{event_when}" in template:
        variables["quando"] = event_when or ""
    return {
        "name": meta_template_name(kind, role),
        "language": META_TEMPLATE_LANGUAGE,
        "category": META_TEMPLATE_CATEGORY,
        "variables": variables,
    }


def _consents_for(conn, pref: str, scope: str) -> List[Dict[str, Any]]:
    rows = _rows(
        conn.execute(
            text("SELECT * FROM wa_care_consents WHERE patient_ref=:pid AND status='GRANTED' AND channel=:ch"),
            {"pid": pref, "ch": CHANNEL},
        )
    )
    return [r for r in rows if scope in (r["content_scopes"] or "").split(",")]


def _schedule_eligibility(conn, sched: Dict[str, Any], at: datetime) -> Tuple[Eligibility, Optional[Dict[str, Any]]]:
    reasons: List[str] = []
    if sched["status"] != "ACTIVE":
        reasons.append(f"agenda {sched['status']}")
    selection = _active_selection(conn, sched["patient_ref"])
    if not selection:
        reasons.append("paciente não selecionado na Web")
    vf = parse_ts(sched["valid_from"])
    vu = parse_ts(sched["valid_until"])
    if vf and at < vf:
        reasons.append("agenda ainda não vigente")
    if vu and at > vu:
        reasons.append("agenda encerrada")
    plan = _row(conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": sched["care_plan_id"]}))
    if not plan:
        return Eligibility(False, reasons + ["plano ausente"]), selection
    elig = _target_eligibility(conn, plan, sched["target_kind"], sched["target_id"], at)
    elig.reasons = reasons + elig.reasons
    elig.ok = not elig.reasons
    return elig, selection


def preview_patient(patient_id: str, engine: Optional[Engine] = None) -> Dict[str, Any]:
    """Prévia individual: o que sairia, para quem, e por que algo está bloqueado."""
    engine = require_schema(engine)
    patient_id = validate_official_id(patient_id, "patient_id")
    pref = patient_ref(patient_id)
    now = utcnow()
    out: List[Dict[str, Any]] = []
    with engine.connect() as conn:
        selection = _active_selection(conn, pref)
        scheds = _rows(
            conn.execute(
                text("SELECT * FROM wa_care_schedules WHERE patient_ref=:pid AND status <> 'CANCELLED'"),
                {"pid": pref},
            )
        )
        all_consents = _rows(
            conn.execute(text("SELECT * FROM wa_care_consents WHERE patient_ref=:pid"), {"pid": pref})
        )
        for sched in scheds:
            elig, _ = _schedule_eligibility(conn, sched, now)
            recipients = []
            if elig.scope:
                for consent in _consents_for(conn, pref, elig.scope):
                    name = _open(
                        consent["authorized_patient_name_enc"],
                        f"wa_care_consents.authorized_name:{consent['consent_id']}",
                    )
                    phone = _open(consent["recipient_phone_enc"], f"wa_care_consents.recipient_phone:{consent['consent_id']}")
                    recipients.append(
                        {
                            "consent_id": consent["consent_id"],
                            "recipient_role": consent["recipient_role"],
                            "recipient_phone_masked": _mask_phone(phone),
                            "message_preview": render_message(
                                elig.message_kind,
                                consent["recipient_role"],
                                content=elig.content,
                                name=name,
                                event_when=elig.event_when,
                            )
                            if elig.ok
                            else None,
                        }
                    )
            reasons = list(elig.reasons)
            if elig.ok and not recipients:
                reasons.append("sem consentimento WhatsApp vigente para este conteúdo")
            out.append(
                {
                    "schedule_id": sched["schedule_id"],
                    "care_plan_id": sched["care_plan_id"],
                    "target_kind": sched["target_kind"],
                    "target_id": sched["target_id"],
                    "local_times": sched["local_times"].split(","),
                    "timezone": sched["timezone"],
                    "status": sched["status"],
                    "eligible": elig.ok and bool(recipients),
                    "blocked_reasons": reasons,
                    "recipients": recipients,
                }
            )
    return {
        "patient_id": patient_id,
        "selected": bool(selection),
        "priority": selection["priority"] if selection else None,
        "consents": [
            {
                "consent_id": c["consent_id"],
                "recipient_role": c["recipient_role"],
                "status": c["status"],
                "content_scopes": c["content_scopes"].split(","),
            }
            for c in all_consents
        ],
        "schedules": out,
        "template_version": TEMPLATE_VERSION,
    }


# --------------------------------------------------------------------------- due / claim


def _occurrences(sched: Dict[str, Any], start: datetime, end: datetime) -> List[datetime]:
    tz = tz_offset(sched["timezone"])
    days = {int(d) for d in sched["days_of_week"].split(",") if d}
    times = [parse_hhmm(t) for t in sched["local_times"].split(",") if t]
    local_start = start.astimezone(tz).date() - timedelta(days=1)
    local_end = end.astimezone(tz).date()
    found: List[datetime] = []
    day = local_start
    while day <= local_end:
        if day.isoweekday() in days:
            for t in times:
                instant = datetime.combine(day, t, tzinfo=tz).astimezone(timezone.utc)
                if start <= instant <= end:
                    found.append(instant)
        day += timedelta(days=1)
    return found


def dispatch_key(schedule_id: str, occurrence: datetime, consent_id: str) -> str:
    raw = f"{schedule_id}|{iso(occurrence)}|{consent_id}"
    return "wa1." + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _expire(conn, now: datetime, grace: timedelta, patient_filter=None) -> None:
    for row in _rows(
        conn.execute(
            text(
                "SELECT dispatch_id, patient_ref, patient_id_enc, scheduled_for, lease_until, status FROM wa_care_dispatches "
                "WHERE status IN ('PENDING','CLAIMED')"
            )
        )
    ):
        if patient_filter is not None and not patient_filter(_pid(row)):
            continue
        if row["status"] == "CLAIMED":
            lease = parse_ts(row["lease_until"])
            if lease and lease < now:
                # Sem recibo: não sabemos se saiu. Nada de reenvio cego; vai para a equipe.
                result = conn.execute(
                    text(
                        "UPDATE wa_care_dispatches SET status='UNCERTAIN', status_reason='lease_expired_no_receipt', "
                        "updated_at=:now WHERE dispatch_id=:id AND status='CLAIMED'"
                    ),
                    {"id": row["dispatch_id"], "now": iso(now)},
                )
                if (result.rowcount or 0) == 1:
                    _open_review(
                        conn,
                        patient_ref=row["patient_ref"],
                        patient_id_enc=row["patient_id_enc"],
                        reason="DELIVERY_UNCERTAIN",
                        dispatch_id=row["dispatch_id"],
                        report_id=None,
                        paused=False,
                    )
        elif parse_ts(row["scheduled_for"]) < now - grace:
            conn.execute(
                text(
                    "UPDATE wa_care_dispatches SET status='EXPIRED', status_reason='not_claimed_in_window', "
                    "updated_at=:now WHERE dispatch_id=:id AND status='PENDING'"
                ),
                {"id": row["dispatch_id"], "now": iso(now)},
            )


WELCOME_DONE_STATUSES = frozenset({"SENT", "DELIVERED", "READ", "DRY_RUN"})


def _welcome_state(conn, consent_id: str) -> str:
    """done | in_flight | blocked | needed. Apresentação vem antes de qualquer conteúdo clínico."""
    rows = _rows(
        conn.execute(
            text("SELECT dispatch_id, status FROM wa_care_dispatches WHERE consent_id=:cid AND message_kind='WELCOME'"),
            {"cid": consent_id},
        )
    )
    statuses = {r["status"] for r in rows}
    if statuses & WELCOME_DONE_STATUSES:
        return "done"
    if statuses & {"PENDING", "CLAIMED"}:
        return "in_flight"
    for r in rows:
        if r["status"] in {"FAILED", "UNCERTAIN"}:
            open_review = conn.execute(
                text("SELECT 1 FROM wa_care_review_items WHERE dispatch_id=:d AND status='OPEN'"),
                {"d": r["dispatch_id"]},
            ).fetchone()
            if open_review:
                return "blocked"
    return "needed"


def _insert_dispatch(conn, *, key: str, sched: Dict[str, Any], selection: Dict[str, Any], consent_id: str, kind: str, at: datetime, now: datetime) -> None:
    conn.execute(
        text(
            "INSERT INTO wa_care_dispatches (dispatch_id, dispatch_key, patient_ref, patient_id_enc, schedule_id, consent_id, "
            "message_kind, scheduled_for, status, attempts, dry_run, created_at, updated_at) VALUES "
            "(:id, :key, :pref, :penc, :sid, :cid, :kind, :at, 'PENDING', 0, :dry, :now, :now) "
            "ON CONFLICT (dispatch_key) DO NOTHING"
        ),
        {
            "id": new_id("wad"),
            "key": key,
            "pref": sched["patient_ref"],
            "penc": selection["patient_id_enc"],
            "sid": sched["schedule_id"],
            "cid": consent_id,
            "kind": kind,
            "at": iso(at),
            "dry": False,
            "now": iso(now),
        },
    )


def _in_window(sched: Dict[str, Any], occ: datetime, start: time, end: time) -> bool:
    local = occ.astimezone(tz_offset(sched["timezone"])).time()
    return start <= local <= end


def _legacy_medication_dispatch_exists(conn, schedule_ids: List[str], occurrence: datetime, consent_id: str) -> bool:
    """Evita segundo envio se a ocorrência já nasceu no modelo agenda×horário."""
    if not schedule_ids:
        return False
    stamp = iso(occurrence)
    for sid in schedule_ids:
        row = conn.execute(
            text(
                "SELECT 1 FROM wa_care_dispatches WHERE dispatch_key=:k AND status NOT IN ('CANCELLED')"
            ),
            {"k": dispatch_key(sid, occurrence, consent_id)},
        ).fetchone()
        if row:
            return True
        row = conn.execute(
            text(
                "SELECT 1 FROM wa_care_dispatches WHERE schedule_id=:sid AND consent_id=:cid "
                "AND scheduled_for=:at AND message_kind='MEDICATION_DOSE' AND status NOT IN ('CANCELLED')"
            ),
            {"sid": sid, "cid": consent_id, "at": stamp},
        ).fetchone()
        if row:
            return True
    return False


def _materialize(conn, now: datetime, grace: timedelta, lookahead: timedelta, patient_filter=None) -> None:
    settings = _settings()
    w_start, w_end = _window(settings)
    query = "SELECT * FROM wa_care_schedules WHERE status='ACTIVE'"
    if patient_filter is not None:
        query = (
            "SELECT s.*, p.patient_id_enc FROM wa_care_schedules s "
            "JOIN wa_care_plans p ON p.care_plan_id=s.care_plan_id AND p.patient_ref=s.patient_ref "
            "WHERE s.status='ACTIVE'"
        )
    scheds = _rows(conn.execute(text(query)))
    medication_slots: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for sched in scheds:
        if patient_filter is not None and not patient_filter(_pid(sched)):
            continue
        # Janela revalidada aqui também (configuração pode ter mudado depois da agenda).
        occs = [o for o in _occurrences(sched, now - grace, now + lookahead) if _in_window(sched, o, w_start, w_end)]
        # Nenhuma ocorrência depois do fim da vigência (ex.: horário da consulta confirmada pela Central).
        valid_until = parse_ts(sched["valid_until"])
        if valid_until:
            occs = [o for o in occs if o < valid_until]
        if not occs:
            continue
        elig, selection = _schedule_eligibility(conn, sched, now)
        if not elig.ok or not selection:
            continue
        for consent in _consents_for(conn, sched["patient_ref"], elig.scope):
            state = _welcome_state(conn, consent["consent_id"])
            if state == "needed":
                first = occs[0]
                local_day = first.astimezone(tz_offset(sched["timezone"])).date().isoformat()
                key = "wa1." + hashlib.sha256(f"WELCOME|{consent['consent_id']}|{local_day}".encode("utf-8")).hexdigest()
                _insert_dispatch(
                    conn, key=key, sched=sched, selection=selection, consent_id=consent["consent_id"],
                    kind="WELCOME", at=first, now=now,
                )
                continue
            if state != "done":
                continue
            if sched["target_kind"] == "MEDICATION":
                for occ in occs:
                    slot = (sched["patient_ref"], iso(occ) or "", consent["consent_id"])
                    bucket = medication_slots.get(slot)
                    if bucket is None:
                        medication_slots[slot] = {
                            "sched": sched,
                            "selection": selection,
                            "consent_id": consent["consent_id"],
                            "occ": occ,
                            "schedule_ids": [sched["schedule_id"]],
                        }
                    else:
                        bucket["schedule_ids"].append(sched["schedule_id"])
                        if sched["schedule_id"] < bucket["sched"]["schedule_id"]:
                            bucket["sched"] = sched
                            bucket["selection"] = selection
                continue
            for occ in occs:
                _insert_dispatch(
                    conn,
                    key=dispatch_key(sched["schedule_id"], occ, consent["consent_id"]),
                    sched=sched,
                    selection=selection,
                    consent_id=consent["consent_id"],
                    kind=elig.message_kind,
                    at=occ,
                    now=now,
                )
    for bucket in medication_slots.values():
        if _legacy_medication_dispatch_exists(conn, bucket["schedule_ids"], bucket["occ"], bucket["consent_id"]):
            continue
        _insert_dispatch(
            conn,
            key=grouped_medication_dispatch_key(bucket["sched"]["patient_ref"], bucket["occ"], bucket["consent_id"]),
            sched=bucket["sched"],
            selection=bucket["selection"],
            consent_id=bucket["consent_id"],
            kind="MEDICATION_DOSE",
            at=bucket["occ"],
            now=now,
        )


def _medication_slot_payload(conn, sched: Dict[str, Any], occ: datetime, now: datetime) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Instruções elegíveis do mesmo paciente no mesmo horário, para um único ``conteudo``."""
    rows = _rows(
        conn.execute(
            text(
                "SELECT * FROM wa_care_schedules WHERE patient_ref=:pid AND status='ACTIVE' AND target_kind='MEDICATION'"
            ),
            {"pid": sched["patient_ref"]},
        )
    )
    parts: List[str] = []
    versions: List[str] = []
    reasons: List[str] = []
    for other in sorted(rows, key=lambda r: r["schedule_id"]):
        if occ not in _occurrences(other, occ, occ):
            continue
        elig, _selection = _schedule_eligibility(conn, other, now)
        if not elig.ok:
            reasons.extend(elig.reasons)
            continue
        if elig.content:
            parts.append(elig.content)
            versions.append(elig.content_version or other["target_id"])
    content = combine_medication_contents(parts)
    if not content:
        return None, None, reasons or ["nenhuma medicação elegível neste horário"]
    version = "med-slot:" + hashlib.sha256("|".join(versions).encode("utf-8")).hexdigest()[:20]
    return content, version, []


def collect_due(
    *,
    now: Optional[datetime] = None,
    claim: bool = True,
    dry_run: bool = False,
    limit: int = 50,
    patient_filter: Optional[Callable[[str], bool]] = None,
    scope_maintenance: bool = False,
    engine: Optional[Engine] = None,
) -> List[Dict[str, Any]]:
    """Gera (idempotente) e devolve os lembretes devidos, revalidando cada um.

    ``dry_run=True``: monta a mensagem, marca o envio como DRY_RUN (terminal) e
    mascara o telefone. Nada pode ser enviado a partir de um item dry-run.
    """
    engine = require_schema(engine)
    settings = _settings()
    now = now or utcnow()
    grace = timedelta(minutes=int(settings.whatsapp_care_plan_grace_minutes))
    lookahead = timedelta(minutes=int(settings.whatsapp_care_plan_lookahead_minutes))
    lease = timedelta(minutes=int(settings.whatsapp_care_plan_claim_lease_minutes))
    items: List[Dict[str, Any]] = []
    with engine.begin() as conn:
        if scope_maintenance and patient_filter is None:
            raise ValueError("scoped maintenance requires a patient filter")
        maintenance_filter = patient_filter if scope_maintenance else None
        _expire(conn, now, grace, maintenance_filter)
        _materialize(conn, now, grace, lookahead, maintenance_filter)
        pending = _rows(conn.execute(text("SELECT * FROM wa_care_dispatches WHERE status='PENDING'")))
        priorities: Dict[str, Tuple[int, int]] = {}
        candidates = []
        defer_hold = timedelta(minutes=DEFERRED_RETRY_MINUTES)
        for d in pending:
            if parse_ts(d["scheduled_for"]) > now + lookahead:
                continue
            if patient_filter and not patient_filter(_pid(d)):
                continue
            if (d.get("status_reason") or "") == DEFERRED_SAME_RECIPIENT:
                held_at = parse_ts(d.get("updated_at"))
                if held_at and held_at + defer_hold > now:
                    continue
            sel = _active_selection(conn, d["patient_ref"])
            priorities[d["dispatch_id"]] = (
                0 if (sel and sel["priority"] == "POST_DISCHARGE") else 1,
                0 if d["message_kind"] == "WELCOME" else 1,
            )
            candidates.append(d)
        candidates.sort(key=lambda d: (priorities[d["dispatch_id"]], str(parse_ts(d["scheduled_for"])), d["dispatch_id"]))
        merged: List[Dict[str, Any]] = []
        seen_med_slots: Dict[Tuple[str, str, str], str] = {}
        for d in candidates:
            if d["message_kind"] == "MEDICATION_DOSE":
                slot = (d["patient_ref"], d["consent_id"], str(d["scheduled_for"]))
                primary = seen_med_slots.get(slot)
                if primary:
                    _cancel_open_dispatches(
                        conn, "dispatch_id=:id", {"id": d["dispatch_id"]}, f"grouped_into:{primary}"
                    )
                    continue
                seen_med_slots[slot] = d["dispatch_id"]
            merged.append(d)
        candidates = merged
        for d in candidates:
            if len(items) >= limit:
                break
            sched = _row(conn.execute(text("SELECT * FROM wa_care_schedules WHERE schedule_id=:id"), {"id": d["schedule_id"]}))
            consent = _row(conn.execute(text("SELECT * FROM wa_care_consents WHERE consent_id=:id"), {"id": d["consent_id"]}))
            elig, selection = _schedule_eligibility(conn, sched, now)
            reasons = list(elig.reasons)
            grouped_content = None
            grouped_version = None
            if d["message_kind"] == "MEDICATION_DOSE":
                grouped_content, grouped_version, slot_reasons = _medication_slot_payload(
                    conn, sched, parse_ts(d["scheduled_for"]), now
                )
                if grouped_content:
                    reasons = []
                else:
                    reasons = slot_reasons or reasons
            if not consent or consent["status"] != "GRANTED" or (
                (elig.scope or ("MEDICATION" if d["message_kind"] == "MEDICATION_DOSE" else None))
                and (elig.scope or "MEDICATION") not in consent["content_scopes"].split(",")
            ):
                reasons.append("consentimento não vigente")
            if reasons:
                _cancel_open_dispatches(conn, "dispatch_id=:id", {"id": d["dispatch_id"]}, "revalidation_failed:" + "; ".join(reasons)[:400])
                continue
            is_welcome = d["message_kind"] == "WELCOME"
            kind = "WELCOME" if is_welcome else (elig.message_kind or d["message_kind"])
            content = None if is_welcome else (grouped_content if d["message_kind"] == "MEDICATION_DOSE" else elig.content)
            event_when = None if is_welcome else elig.event_when
            content_version = "welcome:v1" if is_welcome else (grouped_version or elig.content_version)
            reply_options = [] if is_welcome else (elig.reply_options or REPLY_OPTIONS_MEDICATION)
            phone = _open(consent["recipient_phone_enc"], f"wa_care_consents.recipient_phone:{consent['consent_id']}")
            name = _open(consent["authorized_patient_name_enc"], f"wa_care_consents.authorized_name:{consent['consent_id']}")
            message = render_message(kind, consent["recipient_role"], content=content, name=name, event_when=event_when)
            template = meta_template(kind, consent["recipient_role"], content=content, name=name, event_when=event_when)
            token = None
            lease_until = None
            if dry_run:
                result = conn.execute(
                    text(
                        "UPDATE wa_care_dispatches SET status='DRY_RUN', dry_run=:t, status_reason='dry_run_no_provider_call', "
                        "attempts=attempts+1, content_version=:cv, template_version=:tv, updated_at=:now "
                        "WHERE dispatch_id=:id AND status='PENDING'"
                    ),
                    {"t": True, "cv": content_version, "tv": TEMPLATE_VERSION, "now": iso(now), "id": d["dispatch_id"]},
                )
                if (result.rowcount or 0) != 1:
                    continue
            elif claim:
                token = uuid.uuid4().hex
                lease_until = now + lease
                result = conn.execute(
                    text(
                        "UPDATE wa_care_dispatches SET status='CLAIMED', claim_token=:tok, lease_until=:lease, "
                        "attempts=attempts+1, content_version=:cv, template_version=:tv, updated_at=:now "
                        "WHERE dispatch_id=:id AND status='PENDING'"
                    ),
                    {
                        "tok": token,
                        "lease": iso(lease_until),
                        "cv": content_version,
                        "tv": TEMPLATE_VERSION,
                        "now": iso(now),
                        "id": d["dispatch_id"],
                    },
                )
                if (result.rowcount or 0) != 1:
                    continue  # outro consumidor levou
            items.append(
                {
                    "dispatch_id": d["dispatch_id"],
                    "idempotency_key": d["dispatch_key"],
                    "claim_token": token,
                    "lease_until": iso(lease_until),
                    "dry_run": bool(dry_run),
                    "patient_id": _pid(d),
                    "priority": selection["priority"] if selection else "STANDARD",
                    "message_kind": kind,
                    "scheduled_for": iso(parse_ts(d["scheduled_for"])),
                    "recipient": {
                        "consent_id": consent["consent_id"],
                        "role": consent["recipient_role"],
                        "phone_e164": _mask_phone(phone) if dry_run else phone,
                    },
                    "message_text": message,
                    "meta_template": template,
                    "reply_options": reply_options,
                    "template_version": TEMPLATE_VERSION,
                    "content_version": content_version,
                }
            )
    return items


# --------------------------------------------------------------------------- receipts


def _open_review(conn, *, patient_ref: str, patient_id_enc: str, reason: str, dispatch_id: Optional[str], report_id: Optional[str], paused: bool) -> str:
    rid = new_id("rev")
    conn.execute(
        text(
            "INSERT INTO wa_care_review_items (review_id, patient_ref, patient_id_enc, dispatch_id, report_id, reason_code, "
            "status, routine_paused, created_at) VALUES (:id, :pid, :penc, :did, :rep, :reason, 'OPEN', :paused, :now)"
        ),
        {
            "id": rid,
            "pid": patient_ref,
            "penc": patient_id_enc,
            "did": dispatch_id,
            "rep": report_id,
            "reason": reason,
            "paused": paused,
            "now": iso(utcnow()),
        },
    )
    return rid


def _get_dispatch(conn, dispatch_id: str, patient_filter: Optional[Callable[[str], bool]]) -> Dict[str, Any]:
    row = _row(conn.execute(text("SELECT * FROM wa_care_dispatches WHERE dispatch_id=:id"), {"id": dispatch_id}))
    if not row or (patient_filter and not patient_filter(_pid(row))):
        raise CareNotFound("Envio não encontrado.")
    return row


def report_status(
    dispatch_id: str,
    data: Dict[str, Any],
    *,
    patient_filter: Optional[Callable[[str], bool]] = None,
    engine: Optional[Engine] = None,
) -> Dict[str, Any]:
    """Recibo do provedor. Idempotente por provider_event_id; nunca regride status."""
    engine = require_schema(engine)
    status = data.get("status")
    if status not in PROVIDER_STATUSES:
        raise CareValidationError("status inválido (SENT, DELIVERED, READ, FAILED, SESSION_CLOSED).")
    event_id = (data.get("provider_event_id") or "").strip()
    if not _ID_RE.fullmatch(event_id):
        raise CareValidationError("provider_event_id é obrigatório (idempotência).")
    occurred_at = parse_ts(data.get("occurred_at"))
    provider_message_id = (data.get("provider_message_id") or "").strip() or None
    error_code = (data.get("error_code") or "").strip()[:64] or None
    try:
        with engine.begin() as conn:
            d = _get_dispatch(conn, dispatch_id, patient_filter)
            prev = _row(
                conn.execute(
                    text("SELECT * FROM wa_care_dispatch_events WHERE provider_event_id=:e"), {"e": event_id}
                )
            )
            if prev:
                if prev["dispatch_id"] != dispatch_id:
                    raise CareConflict("provider_event_id já usado em outro envio.")
                return {"dispatch_id": dispatch_id, "status": d["status"], "applied": bool(prev["applied"]), "duplicate": True}
            current = d["status"]
            applied = False
            new_status = current
            review_id = None
            if status == "SESSION_CLOSED":
                # Encerrar o atendimento não resolve alerta nem item de revisão.
                applied = False
            elif current == "CANCELLED":
                applied = False
                if status in {"SENT", "DELIVERED", "READ"}:
                    review_id = _open_review(
                        conn,
                        patient_ref=d["patient_ref"], patient_id_enc=d["patient_id_enc"],
                        reason="SENT_AFTER_INVALIDATION",
                        dispatch_id=dispatch_id,
                        report_id=None,
                        paused=False,
                    )
            elif status == "FAILED":
                if error_code == DEFERRED_SAME_RECIPIENT and current in {"PENDING", "CLAIMED"}:
                    grace = timedelta(minutes=int(_settings().whatsapp_care_plan_grace_minutes))
                    scheduled = parse_ts(d["scheduled_for"])
                    attempts = int(d.get("attempts") or 0)
                    expired = bool(scheduled and scheduled < utcnow() - grace)
                    if expired or attempts >= DEFERRED_MAX_ATTEMPTS:
                        new_status, applied = "FAILED", True
                        review_id = _open_review(
                            conn,
                            patient_ref=d["patient_ref"], patient_id_enc=d["patient_id_enc"],
                            reason="DELIVERY_FAILED",
                            dispatch_id=dispatch_id,
                            report_id=None,
                            paused=False,
                        )
                    else:
                        new_status, applied = "PENDING", True
                elif POSITIVE_RANK.get(current, 99) < POSITIVE_RANK["DELIVERED"] or current == "UNCERTAIN":
                    new_status, applied = "FAILED", True
                    review_id = _open_review(
                        conn,
                        patient_ref=d["patient_ref"], patient_id_enc=d["patient_id_enc"],
                        reason="DELIVERY_FAILED",
                        dispatch_id=dispatch_id,
                        report_id=None,
                        paused=False,
                    )
            else:
                cur_rank = POSITIVE_RANK.get(current, -1 if current in {"FAILED", "UNCERTAIN", "EXPIRED"} else 99)
                if POSITIVE_RANK[status] > cur_rank:
                    new_status, applied = status, True
            if applied:
                conn.execute(
                    text(
                        "UPDATE wa_care_dispatches SET status=:st, status_reason=:reason, "
                        "provider_message_id=COALESCE(:pmid, provider_message_id), "
                        "claim_token=CASE WHEN :st='PENDING' THEN NULL ELSE claim_token END, "
                        "lease_until=CASE WHEN :st='PENDING' THEN NULL ELSE lease_until END, "
                        "updated_at=:now WHERE dispatch_id=:id"
                    ),
                    {"st": new_status, "reason": error_code, "pmid": provider_message_id, "now": iso(utcnow()), "id": dispatch_id},
                )
            conn.execute(
                text(
                    "INSERT INTO wa_care_dispatch_events (event_id, dispatch_id, provider_event_id, event_status, applied, "
                    "occurred_at, received_at, error_code) VALUES (:id, :did, :eid, :st, :ap, :oc, :now, :err)"
                ),
                {
                    "id": new_id("wae"),
                    "did": dispatch_id,
                    "eid": event_id,
                    "st": status,
                    "ap": applied,
                    "oc": iso(occurred_at),
                    "now": iso(utcnow()),
                    "err": error_code,
                },
            )
    except IntegrityError:
        # Corrida com o mesmo provider_event_id: o primeiro venceu.
        return {"dispatch_id": dispatch_id, "duplicate": True}
    return {"dispatch_id": dispatch_id, "status": new_status, "applied": applied, "duplicate": False, "review_id": review_id}


def record_report(
    data: Dict[str, Any],
    *,
    patient_filter: Optional[Callable[[str], bool]] = None,
    engine: Optional[Engine] = None,
) -> Dict[str, Any]:
    """Relato do paciente/cuidador correlacionado a um envio. Nunca conclui nada."""
    engine = require_schema(engine)
    dispatch_id = (data.get("dispatch_id") or "").strip()
    code = data.get("report_code")
    keyword = normalize_keyword(data.get("keyword"))
    if keyword in OPT_OUT_KEYWORDS:
        # "SAIR" vale sempre, mesmo que o botão/código venha diferente.
        code = "OPT_OUT"
    if code not in REPORT_CODES:
        raise CareValidationError("report_code inválido (ou envie keyword=SAIR para opt-out).")
    event_id = (data.get("provider_event_id") or "").strip()
    if not _ID_RE.fullmatch(event_id):
        raise CareValidationError("provider_event_id é obrigatório (idempotência).")
    declared_role = data.get("declared_respondent_role")
    if declared_role is not None and declared_role not in RECIPIENT_ROLES | {"UNKNOWN"}:
        raise CareValidationError("declared_respondent_role inválido.")
    occurred_at = parse_ts(data.get("occurred_at"))
    try:
        with engine.begin() as conn:
            d = _get_dispatch(conn, dispatch_id, patient_filter)
            prev = _row(conn.execute(text("SELECT * FROM wa_care_reports WHERE provider_event_id=:e"), {"e": event_id}))
            if prev:
                if prev["dispatch_id"] != dispatch_id:
                    raise CareConflict("provider_event_id já usado em outro envio.")
                return {"report_id": prev["report_id"], "duplicate": True}
            report_id = new_id("rep")
            conn.execute(
                text(
                    "INSERT INTO wa_care_reports (report_id, provider_event_id, dispatch_id, patient_ref, report_code, "
                    "declared_respondent_role, identity_verified, occurred_at, received_at) VALUES (:id, :eid, :did, :pid, "
                    ":code, :role, :verified, :oc, :now)"
                ),
                {
                    "id": report_id,
                    "eid": event_id,
                    "did": dispatch_id,
                    "pid": d["patient_ref"],
                    "code": code,
                    "role": declared_role,
                    # "Sou o paciente" não prova identidade.
                    "verified": False,
                    "oc": iso(occurred_at),
                    "now": iso(utcnow()),
                },
            )
            review_id = None
            routine = "CONTINUES"
            if code not in RECORD_ONLY_CODES:
                paused = code in PAUSE_CODES | SUSPEND_CODES | REVOKE_CODES
                review_id = _open_review(
                    conn,
                    patient_ref=d["patient_ref"], patient_id_enc=d["patient_id_enc"],
                    reason=f"REPORT_{code}",
                    dispatch_id=dispatch_id,
                    report_id=report_id,
                    paused=paused,
                )
                if code in PAUSE_CODES:
                    _set_consent_status(conn, d["consent_id"], "PAUSED", f"report:{code}")
                    routine = "PAUSED_UNTIL_REVIEW"
                elif code in SUSPEND_CODES:
                    _set_consent_status(conn, d["consent_id"], "SUSPENDED", f"report:{code}")
                    routine = "SUSPENDED_NEEDS_NEW_CONSENT"
                elif code in REVOKE_CODES:
                    _set_consent_status(conn, d["consent_id"], "REVOKED", f"report:{code}")
                    routine = "REVOKED"
    except IntegrityError:
        return {"duplicate": True}
    out = {
        "report_id": report_id,
        "duplicate": False,
        "identity_verified": False,
        "review_id": review_id,
        "routine": routine,
        # Nada é concluído por relato: item/plano/visita/transição seguem iguais.
        "completes_care_item": False,
        "decision": "HUMAN_REVIEW" if review_id else "RECORDED",
        "urgent": code in URGENT_REPORT_CODES,
        "report_code": code,
        # Texto curto aprovado para o SM Click responder (sem conduta clínica).
        "suggested_reply_text": REPLY_TEXTS.get(code),
    }
    return out


# --------------------------------------------------------------------------- team queue


def list_review_items(status: str = "OPEN", patient_id: Optional[str] = None, engine: Optional[Engine] = None) -> List[Dict[str, Any]]:
    engine = require_schema(engine)
    sql = "SELECT * FROM wa_care_review_items WHERE status=:st"
    params: Dict[str, Any] = {"st": status}
    if patient_id:
        sql += " AND patient_ref=:pid"
        params["pid"] = patient_ref(patient_id)
    sql += " ORDER BY created_at"
    with engine.connect() as conn:
        rows = _rows(conn.execute(text(sql), params))
    out = []
    for r in rows:
        item = {k: v for k, v in r.items() if k not in {"patient_ref", "patient_id_enc"}}
        item["patient_id"] = _pid(r)
        item["routine_paused"] = bool(r["routine_paused"])
        item["urgent"] = r["reason_code"] in {f"REPORT_{c}" for c in URGENT_REPORT_CODES}
        for k in ("created_at", "resolved_at"):
            item[k] = iso(parse_ts(r[k])) if r.get(k) else None
        out.append(item)
    # Urgentes (mal-estar / pedido humano) primeiro na fila da enfermeira.
    out.sort(key=lambda i: (not i["urgent"], i["created_at"] or ""))
    return out


def resolve_review_item(review_id: str, data: Dict[str, Any], engine: Optional[Engine] = None) -> Dict[str, Any]:
    engine = require_schema(engine)
    resolved_by = validate_official_id(data.get("resolved_by"), "resolved_by")
    resolution = (data.get("resolution_code") or "").strip()
    if not resolution:
        raise CareValidationError("resolution_code é obrigatório.")
    resume = bool(data.get("resume_routine", False))
    with engine.begin() as conn:
        row = _row(conn.execute(text("SELECT * FROM wa_care_review_items WHERE review_id=:id"), {"id": review_id}))
        if not row:
            raise CareNotFound("Item de revisão não encontrado.")
        if row["status"] != "OPEN":
            raise CareConflict("Item já resolvido.")
        conn.execute(
            text(
                "UPDATE wa_care_review_items SET status='RESOLVED', resolved_by=:by, resolved_at=:now, "
                "resolution_code=:code WHERE review_id=:id"
            ),
            {"by": resolved_by, "now": iso(utcnow()), "code": resolution, "id": review_id},
        )
        resumed = False
        if resume and row["dispatch_id"]:
            d = _row(conn.execute(text("SELECT consent_id FROM wa_care_dispatches WHERE dispatch_id=:id"), {"id": row["dispatch_id"]}))
            consent = _row(conn.execute(text("SELECT * FROM wa_care_consents WHERE consent_id=:id"), {"id": d["consent_id"]}))
            if consent["status"] == "PAUSED":
                conn.execute(
                    text("UPDATE wa_care_consents SET status='GRANTED', status_reason=:r, updated_at=:now WHERE consent_id=:id"),
                    {"r": f"retomado por {resolved_by}", "now": iso(utcnow()), "id": consent["consent_id"]},
                )
                resumed = True
            elif consent["status"] in {"SUSPENDED", "REVOKED"}:
                raise CareConflict("Canal suspenso/revogado: registre novo consentimento em vez de retomar.")
    return {"review_id": review_id, "status": "RESOLVED", "routine_resumed": resumed}


def list_dispatches(patient_id: str, engine: Optional[Engine] = None) -> List[Dict[str, Any]]:
    engine = require_schema(engine)
    with engine.connect() as conn:
        rows = _rows(
            conn.execute(
                text(
                    "SELECT dispatch_id, schedule_id, consent_id, message_kind, scheduled_for, status, status_reason, "
                    "attempts, provider_message_id, dry_run, template_version, content_version FROM wa_care_dispatches "
                    "WHERE patient_ref=:pid ORDER BY scheduled_for DESC"
                ),
                {"pid": patient_ref(patient_id)},
            )
        )
    for r in rows:
        r["scheduled_for"] = iso(parse_ts(r["scheduled_for"]))
        r["dry_run"] = bool(r["dry_run"])
    return rows


def requeue_dispatch(dispatch_id: str, actor: str, *, now: Optional[datetime] = None, engine: Optional[Engine] = None) -> Dict[str, Any]:
    """Decisão humana de tentar de novo o MESMO envio (mesmo dispatch_id/idempotency_key)."""
    engine = require_schema(engine)
    settings = _settings()
    now = now or utcnow()
    grace = timedelta(minutes=int(settings.whatsapp_care_plan_grace_minutes))
    with engine.begin() as conn:
        d = _get_dispatch(conn, dispatch_id, None)
        if d["status"] not in {"FAILED", "UNCERTAIN"}:
            raise CareConflict("Só envio FAILED/UNCERTAIN pode ser retomado.")
        if parse_ts(d["scheduled_for"]) < now - grace:
            raise CareConflict("Fora da janela deste horário; a próxima ocorrência segue a agenda.")
        conn.execute(
            text(
                "UPDATE wa_care_dispatches SET status='PENDING', status_reason=:r, claim_token=NULL, lease_until=NULL, "
                "updated_at=:now WHERE dispatch_id=:id"
            ),
            {"r": f"requeued_by:{actor}", "now": iso(now), "id": dispatch_id},
        )
    return {"dispatch_id": dispatch_id, "status": "PENDING"}


def mark_dry_run(dispatch_id: str, engine: Optional[Engine] = None) -> None:
    engine = require_schema(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE wa_care_dispatches SET status='DRY_RUN', dry_run=:t, status_reason='dry_run_no_provider_call', "
                "updated_at=:now WHERE dispatch_id=:id AND status='CLAIMED'"
            ),
            {"t": True, "now": iso(utcnow()), "id": dispatch_id},
        )


def mark_uncertain(dispatch_id: str, reason: str, engine: Optional[Engine] = None) -> None:
    engine = require_schema(engine)
    with engine.begin() as conn:
        d = _get_dispatch(conn, dispatch_id, None)
        _open_review(
            conn, patient_ref=d["patient_ref"], patient_id_enc=d["patient_id_enc"], reason="DELIVERY_UNCERTAIN", dispatch_id=dispatch_id, report_id=None, paused=False
        )
        conn.execute(
            text(
                "UPDATE wa_care_dispatches SET status='UNCERTAIN', status_reason=:r, updated_at=:now "
                "WHERE dispatch_id=:id AND status='CLAIMED'"
            ),
            {"r": reason[:200], "now": iso(utcnow()), "id": dispatch_id},
        )


# --------------------------------------------------------------------------- retention


def purge_expired(*, now: Optional[datetime] = None, apply: bool = False, engine: Optional[Engine] = None) -> Dict[str, int]:
    """Retenção mínima. ``apply=False`` só conta (padrão).

    - log de envios, recibos e relatos: 90 dias após o horário programado/recebimento;
    - itens de revisão resolvidos: 90 dias após a resolução (abertos nunca saem);
    - telefone e nome de consentimento revogado/suspenso: apagados após 30 dias.
      O registro do consentimento (quem, quando, evidência, revogação) fica como
      prova (LGPD art. 8º §2º) enquanto o plano existir.
    Planos, itens, medicações e agendas seguem o ciclo do plano na Web.
    """
    engine = require_schema(engine)
    now = now or utcnow()
    cutoff = iso(now - timedelta(days=RETENTION_DAYS_OPERATIONAL))
    phone_cutoff = now - timedelta(days=RETENTION_DAYS_PHONE_AFTER_REVOCATION)
    counts = {"review_items": 0, "reports": 0, "dispatch_events": 0, "dispatches": 0, "consent_contacts": 0}
    with engine.begin() as conn:
        resolved = [
            r["review_id"]
            for r in _rows(conn.execute(text("SELECT review_id, resolved_at FROM wa_care_review_items WHERE status='RESOLVED'")))
            if r["resolved_at"] and iso(parse_ts(r["resolved_at"])) < cutoff
        ]
        old_dispatches = [
            r["dispatch_id"]
            for r in _rows(
                conn.execute(text("SELECT dispatch_id, scheduled_for, status FROM wa_care_dispatches"))
            )
            if r["status"] not in {"PENDING", "CLAIMED"} and iso(parse_ts(r["scheduled_for"])) < cutoff
        ]
        if apply:
            for rid in resolved:
                conn.execute(text("DELETE FROM wa_care_review_items WHERE review_id=:id"), {"id": rid})
        counts["review_items"] = len(resolved)
        for did in old_dispatches:
            refs = {
                r["review_id"]
                for r in _rows(conn.execute(text("SELECT review_id FROM wa_care_review_items WHERE dispatch_id=:d"), {"d": did}))
            }
            if refs - set(resolved):
                continue
            reports = conn.execute(text("SELECT COUNT(*) FROM wa_care_reports WHERE dispatch_id=:d"), {"d": did}).scalar() or 0
            events = conn.execute(text("SELECT COUNT(*) FROM wa_care_dispatch_events WHERE dispatch_id=:d"), {"d": did}).scalar() or 0
            if apply:
                conn.execute(text("DELETE FROM wa_care_reports WHERE dispatch_id=:d"), {"d": did})
                conn.execute(text("DELETE FROM wa_care_dispatch_events WHERE dispatch_id=:d"), {"d": did})
                conn.execute(text("DELETE FROM wa_care_dispatches WHERE dispatch_id=:d"), {"d": did})
            counts["reports"] += int(reports)
            counts["dispatch_events"] += int(events)
            counts["dispatches"] += 1
        for c in _rows(
            conn.execute(
                text(
                    "SELECT consent_id, updated_at, recipient_phone_enc FROM wa_care_consents "
                    "WHERE status IN ('REVOKED','SUSPENDED')"
                )
            )
        ):
            if c["recipient_phone_enc"] == "REMOVIDO" or parse_ts(c["updated_at"]) >= phone_cutoff:
                continue
            if apply:
                conn.execute(
                    text(
                        "UPDATE wa_care_consents SET recipient_phone_enc='REMOVIDO', recipient_phone_index=NULL, "
                        "authorized_patient_name_enc=NULL WHERE consent_id=:id"
                    ),
                    {"id": c["consent_id"]},
                )
            counts["consent_contacts"] += 1
    return {**counts, "applied": apply}
