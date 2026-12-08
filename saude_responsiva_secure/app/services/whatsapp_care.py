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

MIGRATION_NAME = "007_whatsapp_care_plan.sql"
TEMPLATE_VERSION = "wa-care-v0-proposto"
CHANNEL = "WHATSAPP"

PLAN_ORIGINS = frozenset({"PERSONALIZED", "ALERT_AFTER_ACS_VISIT", "HOSPITAL_DISCHARGE"})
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
    """Banco ausente ou migração 007 não aplicada."""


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
    """Cria as tabelas da 007. Em Postgres exige ``confirm=True`` (nunca no boot)."""
    engine = _require_engine(engine)
    dialect = (engine.dialect.name or "").lower()
    if dialect != "sqlite" and not confirm:
        raise CareStoreUnavailable(
            "Migração 007 só é aplicada com confirmação explícita "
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
        raise CareStoreUnavailable("Migração 007 (WhatsApp/plano de cuidado) não aplicada.")
    return engine


def _row(result) -> Optional[Dict[str, Any]]:
    row = result.mappings().fetchone()
    return dict(row) if row else None


def _rows(result) -> List[Dict[str, Any]]:
    return [dict(r) for r in result.mappings().fetchall()]


# --------------------------------------------------------------------------- invalidation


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
    now = iso(utcnow())
    with engine.begin() as conn:
        existing = _row(
            conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id})
        )
        if existing and existing["patient_id"] != patient_id:
            raise CareConflict("care_plan_id pertence a outro paciente; Patient 1:N CarePlan não se funde.")
        if existing and version < int(existing["plan_version"]):
            raise CareConflict("Versão do plano mais antiga que a gravada.")
        conn.execute(
            text(
                "INSERT INTO wa_care_plans (care_plan_id, patient_id, origin, status, hospitalization_id, "
                "transition_id, plan_version, responsible_professional_id, timezone, created_by, created_at, updated_at) "
                "VALUES (:id, :pid, :origin, :status, :hosp, :trans, :ver, :resp, :tz, :actor, :now, :now) "
                "ON CONFLICT (care_plan_id) DO UPDATE SET origin=excluded.origin, status=excluded.status, "
                "hospitalization_id=excluded.hospitalization_id, transition_id=excluded.transition_id, "
                "plan_version=excluded.plan_version, responsible_professional_id=excluded.responsible_professional_id, "
                "timezone=excluded.timezone, updated_at=excluded.updated_at"
            ),
            {
                "id": plan_id,
                "pid": patient_id,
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
        "patient_id": row["patient_id"],
        "origin": row["origin"],
        "status": row["status"],
        "hospitalization_id": row["hospitalization_id"],
        "transition_id": row["transition_id"],
        "plan_version": int(row["plan_version"]),
        "responsible_professional_id": row["responsible_professional_id"],
        "timezone": row["timezone"],
    }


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
    content = data.get("patient_content")
    content = content.strip() if isinstance(content, str) and content.strip() else None
    approved_by = validate_official_id(data.get("content_approved_by"), "content_approved_by", required=False)
    event_id = validate_official_id(data.get("official_event_id"), "official_event_id", required=False)
    event_confirmed_at = parse_ts(data.get("event_confirmed_at"))
    event_when = (data.get("event_when_text") or "").strip() or None
    now = utcnow()
    aad = f"wa_care_plan_items.patient_content:{item_id}"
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
        where = (
            "schedule_id IN (SELECT schedule_id FROM wa_care_schedules "
            "WHERE target_kind='CARE_ITEM' AND target_id=:id)"
        )
        if status == "COMPLETED":
            _cancel_open_dispatches(conn, where, {"id": item_id}, "item_completed")
        elif content_changed:
            _cancel_open_dispatches(conn, where, {"id": item_id}, "content_changed")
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
    instruction = data.get("instruction_text")
    instruction = instruction.strip() if isinstance(instruction, str) and instruction.strip() else None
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
    with engine.begin() as conn:
        active = _row(
            conn.execute(
                text("SELECT * FROM wa_care_selections WHERE patient_id=:pid AND status='ACTIVE'"),
                {"pid": patient_id},
            )
        )
        if active:
            raise CareConflict("Paciente já está selecionado; encerre a seleção atual antes de trocar.")
        sid = new_id("sel")
        conn.execute(
            text(
                "INSERT INTO wa_care_selections (selection_id, patient_id, priority, hospitalization_id, transition_id, "
                "status, selected_by, selected_at) VALUES (:sid, :pid, :pr, :h, :t, 'ACTIVE', :by, :now)"
            ),
            {"sid": sid, "pid": patient_id, "pr": priority, "h": hosp, "t": trans, "by": selected_by, "now": iso(utcnow())},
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
        _cancel_open_dispatches(conn, "patient_id=:pid", {"pid": row["patient_id"]}, "selection_ended")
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
                "INSERT INTO wa_care_consents (consent_id, patient_id, channel, recipient_role, recipient_phone_enc, "
                "recipient_phone_index, authorized_patient_name_enc, content_scopes, status, consent_evidence, "
                "identity_verified_by, identity_verification_method, recorded_by, granted_at, updated_at) VALUES "
                "(:id, :pid, :ch, :role, :phone, :pidx, :name, :scopes, 'GRANTED', :ev, :vb, :vm, :rb, :now, :now)"
            ),
            {
                "id": consent_id,
                "pid": patient_id,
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


def _active_selection(conn, patient_id: str) -> Optional[Dict[str, Any]]:
    return _row(
        conn.execute(
            text("SELECT * FROM wa_care_selections WHERE patient_id=:pid AND status='ACTIVE'"),
            {"pid": patient_id},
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
    with engine.begin() as conn:
        if not _active_selection(conn, patient_id):
            raise CareValidationError("Paciente não está selecionado para o canal WhatsApp na Web.")
        plan = _get_plan(conn, plan_id)
        if plan["patient_id"] != patient_id:
            raise CareValidationError("Plano não pertence ao paciente.")
        tz_name = data.get("timezone") or plan["timezone"]
        tz_offset(tz_name)
        elig = _target_eligibility(conn, plan, kind, target_id, max(now, valid_from))
        if not elig.ok:
            raise CareValidationError("Alvo ainda não pode gerar lembrete.", elig.reasons)
        active = _rows(
            conn.execute(
                text("SELECT * FROM wa_care_schedules WHERE patient_id=:pid AND status='ACTIVE'"),
                {"pid": patient_id},
            )
        )
        per_day = len(times) + sum(len(s["local_times"].split(",")) for s in active)
        if per_day > int(settings.whatsapp_care_plan_max_per_patient_day):
            raise CareValidationError(
                f"Limite conservador de {settings.whatsapp_care_plan_max_per_patient_day} lembretes/dia por paciente excedido."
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
                "INSERT INTO wa_care_schedules (schedule_id, patient_id, care_plan_id, target_kind, target_id, local_times, "
                "days_of_week, timezone, valid_from, valid_until, status, created_by, created_at, updated_at) VALUES "
                "(:sid, :pid, :plan, :kind, :tid, :times, :days, :tz, :vf, :vu, 'ACTIVE', :by, :now, :now)"
            ),
            {
                "sid": sid,
                "pid": patient_id,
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

_TEMPLATES = {
    ("CARE_ITEM", "PATIENT"): (
        "Este é um lembrete do cuidado combinado com a equipe: {content}. "
        "Você conseguiu realizar essa atividade ou precisa de ajuda?"
    ),
    ("CARE_ITEM", "CAREGIVER"): (
        "Este é um lembrete do cuidado combinado para {name}: {content}. "
        "A pessoa conseguiu realizar essa atividade ou precisa de ajuda?"
    ),
    ("MEDICATION_DOSE", "PATIENT"): (
        "Este é um lembrete do horário registrado pela equipe para {content}. "
        "Você já seguiu essa orientação neste horário ou tem alguma dúvida?"
    ),
    ("MEDICATION_DOSE", "CAREGIVER"): (
        "Este é um lembrete do horário registrado pela equipe para {content} ({name}). "
        "A pessoa já seguiu essa orientação neste horário ou há alguma dúvida?"
    ),
    ("CONFIRMED_EVENT", "PATIENT"): "Lembrete: {content} em {event_when}. Precisa de ajuda com essa programação?",
    ("CONFIRMED_EVENT", "CAREGIVER"): (
        "Lembrete para {name}: {content} em {event_when}. Precisa de ajuda com essa programação?"
    ),
    ("POST_DISCHARGE_FOLLOWUP", "PATIENT"): (
        "Sobre as orientações recebidas após a alta, há alguma dificuldade para seguir "
        "os cuidados combinados com a equipe?"
    ),
    ("POST_DISCHARGE_FOLLOWUP", "CAREGIVER"): (
        "Sobre as orientações recebidas após a alta de {name}, há alguma dificuldade para "
        "seguir os cuidados combinados com a equipe?"
    ),
}

DOUBT_REPLY_TEXT = "Essa dúvida precisa ser avaliada pela equipe. Não posso orientar mudança de remédio por aqui."


def render_message(kind: str, role: str, *, content: Optional[str], name: Optional[str], event_when: Optional[str]) -> str:
    template = _TEMPLATES[(kind, role)]
    return template.format(
        content=(content or "").rstrip(". "),
        name=name or "",
        event_when=event_when or "",
    )


def _consents_for(conn, patient_id: str, scope: str) -> List[Dict[str, Any]]:
    rows = _rows(
        conn.execute(
            text("SELECT * FROM wa_care_consents WHERE patient_id=:pid AND status='GRANTED' AND channel=:ch"),
            {"pid": patient_id, "ch": CHANNEL},
        )
    )
    return [r for r in rows if scope in (r["content_scopes"] or "").split(",")]


def _schedule_eligibility(conn, sched: Dict[str, Any], at: datetime) -> Tuple[Eligibility, Optional[Dict[str, Any]]]:
    reasons: List[str] = []
    if sched["status"] != "ACTIVE":
        reasons.append(f"agenda {sched['status']}")
    selection = _active_selection(conn, sched["patient_id"])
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
    now = utcnow()
    out: List[Dict[str, Any]] = []
    with engine.connect() as conn:
        selection = _active_selection(conn, patient_id)
        scheds = _rows(
            conn.execute(
                text("SELECT * FROM wa_care_schedules WHERE patient_id=:pid AND status <> 'CANCELLED'"),
                {"pid": patient_id},
            )
        )
        all_consents = _rows(
            conn.execute(text("SELECT * FROM wa_care_consents WHERE patient_id=:pid"), {"pid": patient_id})
        )
        for sched in scheds:
            elig, _ = _schedule_eligibility(conn, sched, now)
            recipients = []
            if elig.scope:
                for consent in _consents_for(conn, patient_id, elig.scope):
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


def _expire(conn, now: datetime, grace: timedelta) -> None:
    for row in _rows(
        conn.execute(
            text(
                "SELECT dispatch_id, patient_id, scheduled_for, lease_until, status FROM wa_care_dispatches "
                "WHERE status IN ('PENDING','CLAIMED')"
            )
        )
    ):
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
                        patient_id=row["patient_id"],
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


def _materialize(conn, now: datetime, grace: timedelta, lookahead: timedelta) -> None:
    scheds = _rows(conn.execute(text("SELECT * FROM wa_care_schedules WHERE status='ACTIVE'")))
    for sched in scheds:
        occs = _occurrences(sched, now - grace, now + lookahead)
        if not occs:
            continue
        elig, _ = _schedule_eligibility(conn, sched, now)
        if not elig.ok:
            continue
        for consent in _consents_for(conn, sched["patient_id"], elig.scope):
            for occ in occs:
                conn.execute(
                    text(
                        "INSERT INTO wa_care_dispatches (dispatch_id, dispatch_key, patient_id, schedule_id, consent_id, "
                        "message_kind, scheduled_for, status, attempts, dry_run, created_at, updated_at) VALUES "
                        "(:id, :key, :pid, :sid, :cid, :kind, :at, 'PENDING', 0, :dry, :now, :now) "
                        "ON CONFLICT (dispatch_key) DO NOTHING"
                    ),
                    {
                        "id": new_id("wad"),
                        "key": dispatch_key(sched["schedule_id"], occ, consent["consent_id"]),
                        "pid": sched["patient_id"],
                        "sid": sched["schedule_id"],
                        "cid": consent["consent_id"],
                        "kind": elig.message_kind,
                        "at": iso(occ),
                        "dry": False,
                        "now": iso(now),
                    },
                )


def collect_due(
    *,
    now: Optional[datetime] = None,
    claim: bool = True,
    limit: int = 50,
    patient_filter: Optional[Callable[[str], bool]] = None,
    engine: Optional[Engine] = None,
) -> List[Dict[str, Any]]:
    """Gera (idempotente) e devolve os lembretes devidos, revalidando cada um."""
    engine = require_schema(engine)
    settings = _settings()
    now = now or utcnow()
    grace = timedelta(minutes=int(settings.whatsapp_care_plan_grace_minutes))
    lookahead = timedelta(minutes=int(settings.whatsapp_care_plan_lookahead_minutes))
    lease = timedelta(minutes=int(settings.whatsapp_care_plan_claim_lease_minutes))
    items: List[Dict[str, Any]] = []
    with engine.begin() as conn:
        _expire(conn, now, grace)
        _materialize(conn, now, grace, lookahead)
        pending = _rows(conn.execute(text("SELECT * FROM wa_care_dispatches WHERE status='PENDING'")))
        priorities: Dict[str, int] = {}
        candidates = []
        for d in pending:
            if parse_ts(d["scheduled_for"]) > now + lookahead:
                continue
            if patient_filter and not patient_filter(d["patient_id"]):
                continue
            sel = _active_selection(conn, d["patient_id"])
            priorities[d["dispatch_id"]] = 0 if (sel and sel["priority"] == "POST_DISCHARGE") else 1
            candidates.append(d)
        candidates.sort(key=lambda d: (priorities[d["dispatch_id"]], str(parse_ts(d["scheduled_for"])), d["dispatch_id"]))
        for d in candidates:
            if len(items) >= limit:
                break
            sched = _row(conn.execute(text("SELECT * FROM wa_care_schedules WHERE schedule_id=:id"), {"id": d["schedule_id"]}))
            consent = _row(conn.execute(text("SELECT * FROM wa_care_consents WHERE consent_id=:id"), {"id": d["consent_id"]}))
            elig, selection = _schedule_eligibility(conn, sched, now)
            reasons = list(elig.reasons)
            if not consent or consent["status"] != "GRANTED" or (elig.scope and elig.scope not in consent["content_scopes"].split(",")):
                reasons.append("consentimento não vigente")
            if reasons:
                _cancel_open_dispatches(conn, "dispatch_id=:id", {"id": d["dispatch_id"]}, "revalidation_failed:" + "; ".join(reasons)[:400])
                continue
            phone = _open(consent["recipient_phone_enc"], f"wa_care_consents.recipient_phone:{consent['consent_id']}")
            name = _open(consent["authorized_patient_name_enc"], f"wa_care_consents.authorized_name:{consent['consent_id']}")
            message = render_message(
                elig.message_kind, consent["recipient_role"], content=elig.content, name=name, event_when=elig.event_when
            )
            token = None
            lease_until = None
            if claim:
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
                        "cv": elig.content_version,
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
                    "patient_id": d["patient_id"],
                    "priority": selection["priority"] if selection else "STANDARD",
                    "message_kind": elig.message_kind,
                    "scheduled_for": iso(parse_ts(d["scheduled_for"])),
                    "recipient": {
                        "consent_id": consent["consent_id"],
                        "role": consent["recipient_role"],
                        "phone_e164": phone,
                    },
                    "message_text": message,
                    "reply_options": elig.reply_options,
                    "template_version": TEMPLATE_VERSION,
                    "content_version": elig.content_version,
                }
            )
    return items


# --------------------------------------------------------------------------- receipts


def _open_review(conn, *, patient_id: str, reason: str, dispatch_id: Optional[str], report_id: Optional[str], paused: bool) -> str:
    rid = new_id("rev")
    conn.execute(
        text(
            "INSERT INTO wa_care_review_items (review_id, patient_id, dispatch_id, report_id, reason_code, status, "
            "routine_paused, created_at) VALUES (:id, :pid, :did, :rep, :reason, 'OPEN', :paused, :now)"
        ),
        {
            "id": rid,
            "pid": patient_id,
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
    if not row or (patient_filter and not patient_filter(row["patient_id"])):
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
                        patient_id=d["patient_id"],
                        reason="SENT_AFTER_INVALIDATION",
                        dispatch_id=dispatch_id,
                        report_id=None,
                        paused=False,
                    )
            elif status == "FAILED":
                if POSITIVE_RANK.get(current, 99) < POSITIVE_RANK["DELIVERED"] or current == "UNCERTAIN":
                    new_status, applied = "FAILED", True
                    review_id = _open_review(
                        conn,
                        patient_id=d["patient_id"],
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
                        "provider_message_id=COALESCE(:pmid, provider_message_id), updated_at=:now WHERE dispatch_id=:id"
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
    if code not in REPORT_CODES:
        raise CareValidationError("report_code inválido.")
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
                    "INSERT INTO wa_care_reports (report_id, provider_event_id, dispatch_id, patient_id, report_code, "
                    "declared_respondent_role, identity_verified, occurred_at, received_at) VALUES (:id, :eid, :did, :pid, "
                    ":code, :role, :verified, :oc, :now)"
                ),
                {
                    "id": report_id,
                    "eid": event_id,
                    "did": dispatch_id,
                    "pid": d["patient_id"],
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
                    patient_id=d["patient_id"],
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
    }
    if code == "DOUBT":
        out["suggested_reply_text"] = DOUBT_REPLY_TEXT
    return out


# --------------------------------------------------------------------------- team queue


def list_review_items(status: str = "OPEN", patient_id: Optional[str] = None, engine: Optional[Engine] = None) -> List[Dict[str, Any]]:
    engine = require_schema(engine)
    sql = "SELECT * FROM wa_care_review_items WHERE status=:st"
    params: Dict[str, Any] = {"st": status}
    if patient_id:
        sql += " AND patient_id=:pid"
        params["pid"] = patient_id
    sql += " ORDER BY created_at"
    with engine.connect() as conn:
        rows = _rows(conn.execute(text(sql), params))
    for r in rows:
        r["routine_paused"] = bool(r["routine_paused"])
        for k in ("created_at", "resolved_at"):
            r[k] = iso(parse_ts(r[k])) if r.get(k) else None
    return rows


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
                    "WHERE patient_id=:pid ORDER BY scheduled_for DESC"
                ),
                {"pid": patient_id},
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
            conn, patient_id=d["patient_id"], reason="DELIVERY_UNCERTAIN", dispatch_id=dispatch_id, report_id=None, paused=False
        )
        conn.execute(
            text(
                "UPDATE wa_care_dispatches SET status='UNCERTAIN', status_reason=:r, updated_at=:now "
                "WHERE dispatch_id=:id AND status='CLAIMED'"
            ),
            {"r": reason[:200], "now": iso(utcnow()), "id": dispatch_id},
        )
