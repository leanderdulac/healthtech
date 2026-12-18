"""Central Operacional no Core: alertas, internações/transições e leitura dos planos de cuidado.

Tabelas da migração 010 (``ops_alerts``, ``ops_care_transitions``, ``ops_record_events``).
Internações NÃO têm tabela própria aqui: o episódio é ``acs_hospitalizations`` (011, app do ACS);
``ops_care_transitions`` guarda só o estado da transição pós-alta, ligado pelo ``hospitalization_id``. Planos de cuidado reutilizam ``wa_care_plans``/``wa_care_plan_items``
(migração 008, WHATSAPP_CARE_PLAN); o território do plano vem do cadastro (``enrollments``)
pelo índice cego ``patient_ref``.

Regras:
- leitura sempre filtrada por território ANTES de LIMIT/OFFSET; sem território → nada;
- toda escrita grava ``source``/``source_ref``/``created_by``/``seed_tag`` e um evento em
  ``ops_record_events`` (só códigos, sem texto clínico livre);
- o nome do paciente é aberto do cadastro (enc1:) e telefone/doenças nunca saem daqui.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.ops.operational_patients import (
    OperationalDbUnavailable,
    TerritoryScope,
    _open_enrollment_field,
    get_engine,
)

logger = logging.getLogger(__name__)

MIGRATION_NAME = "010_central_operacional.sql"
MATRIX_OCCURRENCES_MIGRATION = "012_ops_matrix_occurrences.sql"
RECORD_DETAILS_MIGRATION = "014_ops_record_details.sql"
# 015: consultas/visitas confirmadas pela Central (colunas novas em wa_care_plan_items, da 008). Aplicada à parte
# (depende da 008), por scripts/apply_care_appointments_migration.py.
CARE_APPOINTMENTS_MIGRATION = "015_care_appointments.sql"
ALERT_OVERRIDES_MIGRATION = "016_ops_alert_overrides.sql"
APPOINTMENT_COLUMNS = ("event_scheduled_at", "event_location_enc", "event_state", "event_revision", "event_recorded_by")
ALERT_STATUSES = ("NEW", "IN_REVIEW", "AWAITING_RT", "ESCALATED", "CLOSED")
RISK_LEVELS = ("LOW", "MODERATE", "HIGH", "CRITICAL")
HOSPITALIZATION_STATUSES = ("HOSPITALIZED", "DISCHARGED")
TRANSITION_STATUSES = ("WAITING_COUNTERREFERRAL", "WAITING_CARE_PLAN", "ACTIVE_POST_DISCHARGE", "COMPLETED")
SOURCES = ("ALERT_MATRIX", "RISK_ENGINE", "ACS_APP", "WEB", "DEMO_SEED")
SEVERITY_LEVEL = {"leve": 1, "moderado": 2, "critico": 3}
NURSE_DECISION_SLA = timedelta(hours=2)
POST_DISCHARGE_FIRST_CONTACT = timedelta(hours=48)
MAX_SCOPED_PATIENTS = 5000


class CentralValidationError(ValueError):
    pass


class CentralConflict(RuntimeError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.isoformat()
    return str(value)


def _ts(value: Any, field: str, *, required: bool = True) -> Optional[datetime]:
    if value is None or value == "":
        if required:
            raise CentralValidationError(f"{field} obrigatório")
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise CentralValidationError(f"{field} inválido") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _id(value: Any, field: str, *, required: bool = True) -> Optional[str]:
    if value is None or value == "":
        if required:
            raise CentralValidationError(f"{field} obrigatório")
        return None
    if not isinstance(value, str) or len(value) > 128 or value.strip() != value or any(ord(c) < 32 for c in value):
        raise CentralValidationError(f"{field} inválido")
    return value


def _one_of(value: Any, allowed: Sequence[str], field: str, *, required: bool = True) -> Optional[str]:
    if value is None and not required:
        return None
    if value not in allowed:
        raise CentralValidationError(f"{field} inválido")
    return value


def _engine():
    engine = get_engine()
    if engine is None:
        raise OperationalDbUnavailable("DATABASE_URL não configurada")
    return engine


def _dialect(engine) -> str:
    return (engine.dialect.name or "").lower()


# --------------------------------------------------------------------------- schema


def migration_sql_path(name: str = MIGRATION_NAME) -> Path:
    here = Path(__file__).resolve()
    for candidate in (
        here.parents[2] / "saude_responsiva_secure" / "migrations" / name,
        here.parents[2] / "migrations" / name,
        Path.cwd() / "migrations" / name,
        Path.cwd() / "saude_responsiva_secure" / "migrations" / name,
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(name)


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
    return (
        stmt.replace("TIMESTAMPTZ", "TEXT")
        .replace("BOOLEAN", "INTEGER")
        .replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
    )


def apply_schema(engine=None, *, confirm: bool = False) -> str:
    """Cria as tabelas da 010, da 012 (ocorrências da matriz), da 014 (detalhes das ações da Web)
    e da 016 (trilha de override humano). Em Postgres exige ``confirm=True`` (nunca no boot)."""
    from sqlalchemy import text

    engine = engine or _engine()
    dialect = _dialect(engine)
    if dialect != "sqlite" and not confirm:
        raise OperationalDbUnavailable("Migrações 010/012/014/016 só com confirmação explícita.")
    for name in (MIGRATION_NAME, MATRIX_OCCURRENCES_MIGRATION, RECORD_DETAILS_MIGRATION, ALERT_OVERRIDES_MIGRATION):
        sql = migration_sql_path(name).read_text(encoding="utf-8")
        with engine.begin() as conn:
            for stmt in _split_sql(sql):
                conn.execute(text(_to_sqlite(stmt) if dialect == "sqlite" else stmt))
    return dialect


def apply_appointment_schema(engine=None, *, confirm: bool = False) -> str:
    """Aplica a 015 (colunas de consulta em ``wa_care_plan_items``). Exige a 008 aplicada; em Postgres exige
    ``confirm=True`` (nunca no boot). Idempotente: em SQLite (testes) pula colunas que já existem."""
    from sqlalchemy import text

    engine = engine or _engine()
    dialect = _dialect(engine)
    if dialect != "sqlite" and not confirm:
        raise OperationalDbUnavailable("Migração 015 só com confirmação explícita.")
    sql = migration_sql_path(CARE_APPOINTMENTS_MIGRATION).read_text(encoding="utf-8")
    with engine.begin() as conn:
        if not _table_exists(conn, "wa_care_plan_items"):
            raise OperationalDbUnavailable("migração 008 ausente (wa_care_plan_items)")
        for stmt in _split_sql(sql):
            if dialect == "sqlite":
                column = stmt.split("IF NOT EXISTS", 1)[1].split()[0]
                if _column_exists(conn, "wa_care_plan_items", column):
                    continue
                stmt = _to_sqlite(stmt.replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN"))
            conn.execute(text(stmt))
    return dialect


def appointment_schema_ready(engine=None) -> bool:
    """015 aplicada (todas as colunas de consulta presentes)."""
    engine = engine or _engine()
    with engine.connect() as conn:
        return appointment_schema_ready_conn(conn)


def appointment_schema_ready_conn(conn) -> bool:
    return _table_exists(conn, "wa_care_plan_items") and all(
        _column_exists(conn, "wa_care_plan_items", c) for c in APPOINTMENT_COLUMNS
    )


def schema_ready(engine=None) -> bool:
    from sqlalchemy import text

    engine = engine or _engine()
    query = (
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ops_record_events'"
        if _dialect(engine) == "sqlite"
        else "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_name = 'ops_record_events'"
    )
    with engine.connect() as conn:
        return conn.execute(text(query)).fetchone() is not None


def details_schema_ready(engine=None) -> bool:
    """014 aplicada (correlação + nota cifrada das ações da Web)."""
    engine = engine or _engine()
    with engine.connect() as conn:
        return _table_exists(conn, "ops_record_details")


def overrides_schema_ready(engine=None) -> bool:
    """016 aplicada (trilha append-only de override humano sobre alerta)."""
    engine = engine or _engine()
    with engine.connect() as conn:
        return _table_exists(conn, "ops_alert_overrides")


def matrix_schema_ready(engine=None) -> bool:
    """012 aplicada (histórico de ocorrências da matriz)."""
    engine = engine or _engine()
    with engine.connect() as conn:
        return _table_exists(conn, "ops_matrix_occurrences")


# --------------------------------------------------------------------------- escrita rastreável


_LAST_NS = 0


def _event_id() -> str:
    """Ordenável pela ordem de gravação (desempate de eventos com o mesmo occurred_at)."""
    global _LAST_NS
    import time

    _LAST_NS = max(time.time_ns(), _LAST_NS + 1)
    return f"evt_{_LAST_NS:020d}_{uuid.uuid4().hex[:8]}"


def _event(conn, entity_type: str, entity_id: str, action: str, actor: str, source: str, seed_tag: Optional[str], at: datetime) -> None:
    from sqlalchemy import text

    conn.execute(
        text(
            "INSERT INTO ops_record_events (event_id, entity_type, entity_id, action, actor_ref, source, seed_tag, occurred_at) "
            "VALUES (:id, :et, :eid, :action, :actor, :source, :seed, :at)"
        ),
        {"id": _event_id(), "et": entity_type, "eid": entity_id, "action": action,
         "actor": actor, "source": source, "seed": seed_tag, "at": _iso(at)},
    )


def _territory(data: Dict[str, Any]) -> Tuple[str, str, str]:
    return (
        _id(data.get("municipality_id"), "municipality_id"),
        _id(data.get("ubs_id"), "ubs_id"),
        _id(data.get("microarea_id"), "microarea_id"),
    )


def record_alert(data: Dict[str, Any], *, actor: str, source: str, seed_tag: Optional[str] = None, engine=None) -> Dict[str, Any]:
    """Grava um alerta da Central (idempotente por (source, source_ref))."""
    from sqlalchemy import text

    engine = engine or _engine()
    source = _one_of(source, SOURCES, "source")
    actor = _id(actor, "actor")
    alert_id = _id(data.get("alert_id") or f"alt_{uuid.uuid4().hex[:20]}", "alert_id")
    patient_id = _id(data.get("patient_id"), "patient_id")
    mun, ubs, micro = _territory(data)
    level = data.get("alert_level")
    if level not in (1, 2, 3):
        raise CentralValidationError("alert_level inválido")
    status = _one_of(data.get("status", "NEW"), ALERT_STATUSES, "status")
    risk = _one_of(data.get("risk_level"), RISK_LEVELS, "risk_level", required=False)
    role = _one_of(data.get("responsible_role", "NURSE"), ("NURSE", "OPERATIONS_RT"), "responsible_role", required=False)
    occurred = _ts(data.get("occurred_at"), "occurred_at")
    received = _ts(data.get("received_at") or occurred, "received_at")
    deadline = _ts(data.get("nurse_conduct_deadline_at"), "nurse_conduct_deadline_at", required=False) or received + NURSE_DECISION_SLA
    closed = _ts(data.get("closed_at"), "closed_at", required=False)
    if status == "CLOSED" and closed is None:
        closed = received
    source_ref = _id(data.get("source_ref"), "source_ref", required=False)
    alert_type = _id(data.get("alert_type"), "alert_type")
    display_name = data.get("display_name")
    if display_name is not None and (not isinstance(display_name, str) or len(display_name) > 200):
        raise CentralValidationError("display_name inválido")
    now = utcnow()
    with engine.begin() as conn:
        if source_ref:
            existing = conn.execute(
                text("SELECT alert_id FROM ops_alerts WHERE source=:s AND source_ref=:r"), {"s": source, "r": source_ref}
            ).fetchone()
            if existing:
                return {"alert_id": existing[0], "created": False}
        if conn.execute(text("SELECT 1 FROM ops_alerts WHERE alert_id=:id"), {"id": alert_id}).fetchone():
            raise CentralConflict("alert_id já existe")
        _insert_alert(conn, {
            "id": alert_id, "pid": patient_id, "mun": mun, "ubs": ubs, "micro": micro, "lvl": level, "type": alert_type,
            "name": display_name, "risk": risk, "status": status, "role": role, "occ": _iso(occurred), "rec": _iso(received),
            "dl": _iso(deadline), "closed": _iso(closed), "source": source, "sref": source_ref,
            "ever": data.get("engine_version"), "seed": seed_tag, "actor": actor, "now": _iso(now)})
        _event(conn, "ALERT", alert_id, "ALERT_RECORDED", actor, source, seed_tag, received)
        if status == "CLOSED":
            _event(conn, "ALERT", alert_id, "ALERT_CLOSED", actor, source, seed_tag, closed)
    return {"alert_id": alert_id, "created": True}


def _insert_alert(conn, values: Dict[str, Any]) -> None:
    from sqlalchemy import text

    conn.execute(
        text(
            "INSERT INTO ops_alerts (alert_id, patient_id, municipality_id, ubs_id, microarea_id, alert_level, alert_type, "
            "display_name, risk_level, status, responsible_role, occurred_at, received_at, nurse_conduct_deadline_at, closed_at, "
            "source, source_ref, engine_version, seed_tag, version, created_by, created_at, updated_at) VALUES "
            "(:id, :pid, :mun, :ubs, :micro, :lvl, :type, :name, :risk, :status, :role, :occ, :rec, :dl, :closed, "
            ":source, :sref, :ever, :seed, 1, :actor, :now, :now)"
        ),
        values,
    )


def alert_from_matrix(patient_id: str, territory: Dict[str, str], matrix: Dict[str, Any], *, occurred_at: Any,
                      reading_ref: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Converte o resultado da matriz de 158 regras (motor de telemetria) em payload de ``record_alert``.

    Só a regra principal vira alerta; nome e gravidade vêm do catálogo do motor, nunca inferidos aqui.
    """
    rule_id = matrix.get("primary_rule_id") or matrix.get("rule_id")
    severity = matrix.get("max_severity") or matrix.get("severity")
    if not rule_id or severity not in SEVERITY_LEVEL:
        return None
    try:
        from src.clinical_intelligence.alert_matrix_rules import rules_catalog

        catalog = {r["rule_id"]: r for r in rules_catalog()}
    except Exception:  # catálogo indisponível: sem nome, mas com a regra
        catalog = {}
    rule = catalog.get(rule_id, {})
    # Gravidade final da leitura (pode subir pelo fluxo de cuidado) nunca fica abaixo da do catálogo.
    level = max(SEVERITY_LEVEL.get(rule.get("severity"), 0), SEVERITY_LEVEL[severity])
    return {
        "patient_id": patient_id, **territory, "alert_level": level, "alert_type": rule_id,
        "display_name": rule.get("name"), "occurred_at": occurred_at, "status": "NEW",
        "responsible_role": "NURSE", "source_ref": reading_ref, "engine_version": matrix.get("matrix_version"),
    }


# --------------------------------------------------------------------------- matriz → Central (ingest dos relógios)
#
# Política aprovada pelo Leandro em 11/12/2026 (docs/engineering/CENTRAL_OPERACIONAL_CORE.md):
#   critico  → alerta nível 3 na hora (prazo no mesmo dia);
#   moderado → alerta nível 2 (48 h), salvo quando o filtro de falso positivo da matriz marca a leitura: só histórico;
#   leve     → só histórico; vira alerta nível 1 (7 dias) na 3ª vez da mesma regra em 7 dias no mesmo paciente;
#   none     → nada.
# Só regra da matriz (rule hit) abre alerta; predição do modelo, escore ou fluxo sozinhos nunca abrem.
# No máximo um alerta aberto por paciente + regra: ocorrências novas entram na timeline (ops_record_events) e o
# nível só sobe (nunca desce sozinho). SLA de decisão da Enfermeira continua 2 h a partir do recebimento.

MATRIX_ACTOR = "core:alert_matrix"
MATRIX_SOURCE = "ALERT_MATRIX"
LEVE_REPEAT_THRESHOLD = 3
LEVE_REPEAT_WINDOW = timedelta(days=7)
_SEVERITY_RANK = {"leve": 1, "moderado": 2, "critico": 3}


def matrix_alerts_enabled() -> bool:
    """Chave de desligamento sem deploy de código: ``CENTRAL_MATRIX_ALERTS=off``."""
    return os.getenv("CENTRAL_MATRIX_ALERTS", "on").strip().lower() not in ("off", "0", "false", "no")


def _matched_hits(ca: Dict[str, Any]) -> List[Dict[str, Any]]:
    hits = ca.get("rule_hits") or []
    if not isinstance(hits, list):
        return []
    return [h for h in hits if isinstance(h, dict) and h.get("rule_id") and h.get("matched", True)
            and h.get("severity") in SEVERITY_LEVEL]


def matrix_decision(clinical_alerts: Any) -> Dict[str, Any]:
    """Aplica a política à saída da matriz (``clinical_alerts`` do ingest). Puro: não toca no banco.

    ``action``: ``alert`` (nível já definido), ``leve`` (histórico; nível 1 só na 3ª ocorrência em 7 dias),
    ``history_fp`` (histórico marcado pelo filtro de falso positivo) ou ``ignore``.
    """
    ca = clinical_alerts if isinstance(clinical_alerts, dict) else {}
    hits = _matched_hits(ca)
    rule_id = ca.get("primary_rule_id")
    severity = str(ca.get("severity") or "none")
    filtered = bool(ca.get("is_false_positive")) or str(ca.get("decision") or "").startswith("suppressed")
    base: Dict[str, Any] = {"rule_id": None, "severity": severity, "level": None}
    if not hits:
        # Sem disparo de regra: ML, escore, doença ou fluxo sozinhos não abrem alerta.
        return {**base, "action": "ignore", "reason": "sem_regra_da_matriz"}
    if not rule_id or not ca.get("is_true_alert"):
        if filtered:  # a matriz segurou a leitura (falso positivo / qualidade): fica no histórico
            best = max(hits, key=lambda h: _SEVERITY_RANK[h["severity"]])
            return {**base, "rule_id": best["rule_id"], "severity": best["severity"], "action": "history_fp",
                    "reason": "filtro_falso_positivo"}
        return {**base, "action": "ignore", "reason": "matriz_sem_alerta"}
    if not any(h["rule_id"] == rule_id for h in hits):
        return {**base, "action": "ignore", "reason": "regra_principal_sem_disparo"}
    if severity not in SEVERITY_LEVEL:
        return {**base, "action": "ignore", "reason": "severidade_none"}
    base["rule_id"] = rule_id
    if severity == "critico":
        return {**base, "action": "alert", "level": 3, "reason": "critico"}
    if filtered:
        return {**base, "action": "history_fp", "reason": "filtro_falso_positivo"}
    if severity == "moderado":
        return {**base, "action": "alert", "level": 2, "reason": "moderado"}
    return {**base, "action": "leve", "reason": "leve"}


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _safe_ref(value: Any) -> Optional[str]:
    try:
        return _id(value, "reading_ref", required=False)
    except CentralValidationError:
        return None


def _enrollment_territory(conn, patient_id: str) -> Optional[Dict[str, str]]:
    from sqlalchemy import text

    if not _table_exists(conn, "enrollments"):
        return None
    row = conn.execute(text("SELECT municipality_id, ubs_id, microarea_id FROM enrollments WHERE patient_id=:p"),
                       {"p": patient_id}).mappings().fetchone()
    if not row:
        return None
    territory = {k: (row[k] or "").strip() for k in ("municipality_id", "ubs_id", "microarea_id")}
    return territory if all(territory.values()) else None


def ingest_matrix_result(patient_id: str, clinical_alerts: Any, *, occurred_at: Any = None, received_at: Any = None,
                         reading_ref: Optional[str] = None, seed_tag: Optional[str] = None, engine=None) -> Dict[str, Any]:
    """Liga a saída da matriz de uma leitura recém-aceita à Central (``ops_alerts`` + ``ops_matrix_occurrences``).

    ``occurred_at`` = horário da leitura (janela dos 7 dias); ``received_at`` = recebimento no Core (SLA de 2 h e
    prazo por nível). Idempotente por (paciente, regra, reading_ref). Quem chama deve engolir exceções.
    """
    from sqlalchemy import text

    decision = matrix_decision(clinical_alerts)
    result: Dict[str, Any] = {**decision, "outcome": None, "alert_id": None}
    if decision["action"] == "ignore":
        return result
    engine = engine or get_engine()
    if engine is None:
        result["outcome"] = "SKIPPED_NO_DB"
        return result
    pid = _id(patient_id, "patient_id")
    rule_id = decision["rule_id"]
    severity = decision["severity"]
    now = utcnow()
    at = _utc(_ts(occurred_at, "occurred_at", required=False) or now)
    received = _utc(_ts(received_at, "received_at", required=False) or now)
    ref = _safe_ref(reading_ref)
    ca = clinical_alerts if isinstance(clinical_alerts, dict) else {}
    with engine.begin() as conn:
        if _dialect(engine) == "postgresql":
            # Nunca segurar a ingestão: espera curta por trava/consulta e serialização por paciente + regra.
            conn.execute(text("SET LOCAL lock_timeout = '2s'"))
            conn.execute(text("SET LOCAL statement_timeout = '3s'"))
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"ops_matrix:{pid}:{rule_id}"})
        if not (_table_exists(conn, "ops_matrix_occurrences") and _table_exists(conn, "ops_alerts")):
            result["outcome"] = "SKIPPED_NO_SCHEMA"
            return result
        if ref and conn.execute(
            text("SELECT 1 FROM ops_matrix_occurrences WHERE patient_id=:p AND rule_id=:r AND reading_ref=:ref"),
            {"p": pid, "r": rule_id, "ref": ref},
        ).fetchone():
            result["outcome"] = "DUPLICATE_READING"
            return result
        open_alert = conn.execute(
            text("SELECT alert_id, alert_level FROM ops_alerts WHERE source=:s AND patient_id=:p AND alert_type=:r "
                 "AND status <> 'CLOSED' ORDER BY received_at DESC, alert_id ASC LIMIT 1"),
            {"s": MATRIX_SOURCE, "p": pid, "r": rule_id},
        ).mappings().fetchone()

        counted = decision["action"] == "leve"
        want: Optional[int] = decision["level"]
        earlier: List[Dict[str, Any]] = []
        outcome = "HISTORY"
        if decision["action"] == "history_fp":
            outcome = "HISTORY_FALSE_POSITIVE"
        elif decision["action"] == "leve":
            if open_alert is not None:
                want = 1  # alerta já aberto para a regra: a ocorrência entra na timeline
            else:
                # Leves ainda não consumidas por um alerta (alert_id nulo) dentro dos 7 dias desta leitura.
                rows = conn.execute(
                    text("SELECT occurrence_id, occurred_at FROM ops_matrix_occurrences WHERE patient_id=:p AND rule_id=:r "
                         "AND counted = :t AND alert_id IS NULL ORDER BY occurred_at DESC LIMIT 200"),
                    {"p": pid, "r": rule_id, "t": True},
                ).mappings().fetchall()
                start = at - LEVE_REPEAT_WINDOW
                earlier = [dict(r, at=_utc(_ts(r["occurred_at"], "occurred_at"))) for r in rows]
                earlier = [r for r in earlier if start <= r["at"] <= at]
                if len(earlier) + 1 >= LEVE_REPEAT_THRESHOLD:
                    want = 1
                else:
                    earlier = []

        alert_id: Optional[str] = None
        if want:
            if open_alert is not None:
                alert_id = open_alert["alert_id"]
                _event(conn, "ALERT", alert_id, "ALERT_MATRIX_REPEAT", MATRIX_ACTOR, MATRIX_SOURCE, seed_tag, at)
                if want > int(open_alert["alert_level"]):
                    conn.execute(
                        text("UPDATE ops_alerts SET alert_level=:lvl, received_at=:rec, nurse_conduct_deadline_at=:dl, "
                             "version=version+1, updated_at=:now WHERE alert_id=:id"),
                        {"lvl": want, "rec": _iso(received), "dl": _iso(received + NURSE_DECISION_SLA),
                         "now": _iso(now), "id": alert_id},
                    )
                    _event(conn, "ALERT", alert_id, "ALERT_LEVEL_RAISED", MATRIX_ACTOR, MATRIX_SOURCE, seed_tag, received)
                outcome = "ALERT_UPDATED"
            else:
                territory = _enrollment_territory(conn, pid)
                if territory is None:
                    outcome = "NO_TERRITORY"  # sem município/UBS/microárea a Central não tem onde mostrar
                    alert_id = None
                else:
                    payload = alert_from_matrix(pid, territory, {"primary_rule_id": rule_id, "severity": severity,
                                                                 "matrix_version": ca.get("matrix_version")},
                                                occurred_at=at, reading_ref=ref) or {}
                    alert_id = f"alt_{uuid.uuid4().hex[:20]}"
                    first_at = min([r["at"] for r in earlier] + [at])
                    _insert_alert(conn, {
                        "id": alert_id, "pid": pid, "mun": territory["municipality_id"], "ubs": territory["ubs_id"],
                        "micro": territory["microarea_id"], "lvl": want, "type": rule_id,
                        "name": payload.get("display_name"), "risk": None, "status": "NEW", "role": "NURSE",
                        "occ": _iso(first_at), "rec": _iso(received), "dl": _iso(received + NURSE_DECISION_SLA),
                        "closed": None, "source": MATRIX_SOURCE, "sref": f"mtx:{alert_id}",
                        "ever": payload.get("engine_version"), "seed": seed_tag, "actor": MATRIX_ACTOR, "now": _iso(now)})
                    for prev in sorted(earlier, key=lambda r: r["at"]):
                        _event(conn, "ALERT", alert_id, "ALERT_MATRIX_REPEAT", MATRIX_ACTOR, MATRIX_SOURCE, seed_tag, prev["at"])
                        conn.execute(text("UPDATE ops_matrix_occurrences SET alert_id=:a WHERE occurrence_id=:o"),
                                     {"a": alert_id, "o": prev["occurrence_id"]})
                    _event(conn, "ALERT", alert_id, "ALERT_RECORDED", MATRIX_ACTOR, MATRIX_SOURCE, seed_tag, received)
                    outcome = "ALERT_OPENED"
        conn.execute(
            text("INSERT INTO ops_matrix_occurrences (occurrence_id, patient_id, rule_id, severity, outcome, counted, alert_id, "
                 "reading_ref, matrix_version, seed_tag, occurred_at, created_at) VALUES (:id, :p, :r, :sev, :out, :c, :a, "
                 ":ref, :ver, :seed, :at, :now)"),
            {"id": f"mo_{uuid.uuid4().hex[:24]}", "p": pid, "r": rule_id, "sev": severity, "out": outcome, "c": counted,
             "a": alert_id, "ref": ref, "ver": ca.get("matrix_version"), "seed": seed_tag, "at": _iso(at), "now": _iso(now)},
        )
    result.update(outcome=outcome, alert_id=alert_id, level=want)
    return result


def record_transition(hospitalization_id: str, data: Dict[str, Any], *, actor: str, source: str, seed_tag: Optional[str] = None,
                      engine=None) -> Dict[str, Any]:
    """Grava/atualiza o estado da transição de um episódio com alta em acs_hospitalizations (011). O episódio em si
    (internação/alta) é escrito só pela API do ACS; aqui não se cria nem se altera internação."""
    from sqlalchemy import text

    engine = engine or _engine()
    source = _one_of(source, SOURCES, "source")
    actor = _id(actor, "actor")
    hid = _id(hospitalization_id, "hospitalization_id")
    t_status = _one_of(data.get("status", "WAITING_CARE_PLAN"), TRANSITION_STATUSES, "status")
    score = data.get("risk_score_at_discharge")
    if score is not None and (not isinstance(score, int) or isinstance(score, bool) or not 0 <= score <= 100):
        raise CentralValidationError("risk_score_at_discharge inválido")
    now = utcnow()
    with engine.begin() as conn:
        if not _table_exists(conn, "acs_hospitalizations"):
            raise CentralValidationError("acs_hospitalizations (011) ausente")
        h = conn.execute(text("SELECT ubs_id, status, discharged_at FROM acs_hospitalizations WHERE hospitalization_id=:id"), {"id": hid}).mappings().fetchone()
        if not h:
            raise CentralValidationError("episódio inexistente")
        if h["status"] != "DISCHARGED" or h["discharged_at"] is None:
            raise CentralConflict("transição só existe após a alta")
        discharged = _ts(h["discharged_at"], "discharged_at")
        first_contact = _ts(data.get("first_contact_at"), "first_contact_at", required=False)
        completed = _ts(data.get("completed_at"), "completed_at", required=False)
        if t_status == "COMPLETED" and completed is None:
            completed = first_contact or now
        values = {
            "hid": hid, "status": t_status,
            "dest": _id(data.get("destination_health_unit_id", h["ubs_id"]), "destination_health_unit_id", required=False),
            "score": score, "risk": _one_of(data.get("risk_level_at_discharge"), RISK_LEVELS, "risk_level_at_discharge", required=False),
            "plan": _id(data.get("care_plan_id"), "care_plan_id", required=False),
            "resp": _id(data.get("responsible_professional_id"), "responsible_professional_id", required=False),
            "fdl": _iso(discharged + POST_DISCHARGE_FIRST_CONTACT), "fc": _iso(first_contact),
            "cr": _one_of(data.get("counterreferral_status", "PENDING"), ("PENDING", "AVAILABLE_TO_UNIT"), "counterreferral_status"),
            "done": _iso(completed), "source": source, "seed": seed_tag, "actor": actor, "now": _iso(now),
        }
        current = conn.execute(text("SELECT transition_id, first_contact_at, status FROM ops_care_transitions WHERE hospitalization_id=:hid"),
                               {"hid": hid}).mappings().fetchone()
        if current:
            tid = current["transition_id"]
            conn.execute(text(
                "UPDATE ops_care_transitions SET status=:status, destination_health_unit_id=:dest, risk_score_at_discharge=:score, "
                "risk_level_at_discharge=:risk, care_plan_id=:plan, responsible_professional_id=:resp, first_contact_deadline_at=:fdl, "
                "first_contact_at=:fc, counterreferral_status=:cr, completed_at=:done, version=version+1, updated_at=:now "
                "WHERE hospitalization_id=:hid"), values)
        else:
            tid = f"{hid}:transicao"
            conn.execute(text(
                "INSERT INTO ops_care_transitions (transition_id, hospitalization_id, status, destination_health_unit_id, "
                "risk_score_at_discharge, risk_level_at_discharge, care_plan_id, responsible_professional_id, "
                "first_contact_deadline_at, first_contact_at, counterreferral_status, completed_at, source, source_ref, seed_tag, "
                "version, created_by, created_at, updated_at) VALUES (:tid, :hid, :status, :dest, :score, :risk, :plan, :resp, "
                ":fdl, :fc, :cr, :done, :source, NULL, :seed, 1, :actor, :now, :now)"), {**values, "tid": tid})
            _event(conn, "CARE_TRANSITION", tid, "TRANSITION_OPENED", actor, source, seed_tag, discharged)
        if first_contact and not (current and current["first_contact_at"]):
            _event(conn, "CARE_TRANSITION", tid, "FIRST_CONTACT_RECORDED", actor, source, seed_tag, first_contact)
        if t_status == "COMPLETED" and not (current and current["status"] == "COMPLETED"):
            _event(conn, "CARE_TRANSITION", tid, "TRANSITION_COMPLETED", actor, source, seed_tag, completed)
    return {"hospitalization_id": hid, "transition_id": tid}


# --------------------------------------------------------------------------- leitura por território


def _territory_where(prefix: str, territories: Sequence[TerritoryScope], params: Dict[str, Any]) -> str:
    parts: List[str] = []
    for idx, scope in enumerate(territories):
        params[f"m{idx}"] = scope.municipality_id
        clause = f"{prefix}.municipality_id = :m{idx}"
        if scope.ubs_id is not None:
            params[f"u{idx}"] = scope.ubs_id
            clause += f" AND {prefix}.ubs_id = :u{idx}"
            if scope.microarea_id is not None:
                params[f"a{idx}"] = scope.microarea_id
                clause += f" AND {prefix}.microarea_id = :a{idx}"
        parts.append(f"({clause})")
    return "(" + " OR ".join(parts) + ")"


def _programs(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _patient(m: Dict[str, Any], patient_id: str) -> Optional[Dict[str, Any]]:
    if not m.get("e_display_name"):
        return None
    return {
        "patient_id": patient_id,
        "display_name": _open_enrollment_field(m["e_display_name"], "enrollment.display_name"),
        "programs": _programs(m.get("e_programs")),
        "is_demo": bool(m.get("e_is_demo")),
        "municipality_id": m.get("e_municipality_id"),
        "ubs_id": m.get("e_ubs_id"),
    }


_PATIENT_COLS = (
    "e.display_name AS e_display_name, e.programs AS e_programs, e.is_demo AS e_is_demo, "
    "e.municipality_id AS e_municipality_id, e.ubs_id AS e_ubs_id"
)


def _events(conn, entity_type: str, ids: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
    from sqlalchemy import bindparam, text

    ids = list(ids)
    out: Dict[str, List[Dict[str, Any]]] = {i: [] for i in ids}
    if not ids:
        return out
    rows = conn.execute(
        text(
            "SELECT event_id, entity_id, action, source, seed_tag, occurred_at FROM ops_record_events "
            "WHERE entity_type = :et AND entity_id IN :ids ORDER BY occurred_at ASC, event_id ASC"
        ).bindparams(bindparam("ids", expanding=True)),
        {"et": entity_type, "ids": ids},
    ).mappings().fetchall()
    details: Dict[str, Dict[str, Any]] = {}
    if rows and _table_exists(conn, "ops_record_details"):
        # 014: motivo + nota cifrada + profissional das ações da Web (só para quem já leu pelo território autorizado).
        from src.ops.central_commands import open_note

        for d in conn.execute(
            text("SELECT event_id, reason_code, note_enc, actor_ref FROM ops_record_details WHERE event_id IN :ids")
            .bindparams(bindparam("ids", expanding=True)),
            {"ids": [r["event_id"] for r in rows]},
        ).mappings().fetchall():
            details[d["event_id"]] = dict(d)
    for r in rows:
        item = {"event_id": r["event_id"], "action": r["action"], "source": r["source"],
                "demo_seed": bool(r["seed_tag"]), "at": _iso(r["occurred_at"])}
        d = details.get(r["event_id"])
        if d:
            actor = d["actor_ref"] or ""
            item.update(reason_code=d["reason_code"], note=open_note(d["note_enc"], r["event_id"]),
                        actor_professional_id=actor[4:] if actor.startswith("web:") else None)
        out[r["entity_id"]].append(item)
    return out


def _paged(conn, count_sql: str, rows_sql: str, params: Dict[str, Any], limit: int, offset: int):
    from sqlalchemy import text

    total = int(conn.execute(text(count_sql), params).scalar_one())
    rows = conn.execute(text(rows_sql), dict(params, limit=int(limit), offset=int(offset))).mappings().fetchall()
    return total, [dict(r) for r in rows]


def list_alerts(territories: Sequence[TerritoryScope], limit: int = 50, offset: int = 0, *,
                status: Optional[str] = None, alert_id: Optional[str] = None):
    scopes = list(territories)
    if not scopes:
        return [], 0
    params: Dict[str, Any] = {}
    where = " WHERE " + _territory_where("a", scopes, params)
    if status:
        where += " AND a.status = :status"
        params["status"] = status
    if alert_id:
        where += " AND a.alert_id = :alert_id"
        params["alert_id"] = alert_id
    try:
        with _engine().connect() as conn:
            total, rows = _paged(
                conn, f"SELECT COUNT(*) FROM ops_alerts a{where}",
                f"SELECT a.*, {_PATIENT_COLS} FROM ops_alerts a LEFT JOIN enrollments e ON e.patient_id = a.patient_id{where} "
                "ORDER BY a.received_at DESC, a.alert_id ASC LIMIT :limit OFFSET :offset", params, limit, offset)
            events = _events(conn, "ALERT", [r["alert_id"] for r in rows])
    except OperationalDbUnavailable:
        raise
    except Exception as exc:
        logger.warning("Falha ao listar alertas: %s", type(exc).__name__)
        raise OperationalDbUnavailable(type(exc).__name__) from exc
    items = [{
        "alert_id": r["alert_id"], "patient_id": r["patient_id"], "municipality_id": r["municipality_id"], "ubs_id": r["ubs_id"],
        "microarea_id": r["microarea_id"], "alert_level": int(r["alert_level"]), "alert_type": r["alert_type"],
        "display_name": r["display_name"], "risk_level": r["risk_level"], "status": r["status"],
        "responsible_role": r["responsible_role"], "occurred_at": _iso(r["occurred_at"]), "received_at": _iso(r["received_at"]),
        "nurse_conduct_deadline_at": _iso(r["nurse_conduct_deadline_at"]), "closed_at": _iso(r["closed_at"]),
        "source": r["source"], "demo_seed": bool(r["seed_tag"]), "version": int(r["version"] or 1),
        "created_at": _iso(r["created_at"]), "updated_at": _iso(r["updated_at"]),
        "events": events.get(r["alert_id"], []), "patient": _patient(r, r["patient_id"]),
    } for r in rows]
    return items, total


READMISSION_WINDOW = timedelta(days=30)
_HOSP_SELECT = ("hospitalization_id, patient_id, municipality_id, ubs_id, microarea_id, status, admitted_at, discharged_at, "
                "admission, version, created_at, updated_at")


def _table_exists(conn, name: str) -> bool:
    from sqlalchemy import inspect
    return inspect(conn).has_table(name)


def _column_exists(conn, table: str, column: str) -> bool:
    from sqlalchemy import inspect
    try:
        return any(c.get("name") == column for c in inspect(conn).get_columns(table))
    except Exception:
        return False


def _derived_transition(r: Dict[str, Any], plan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Alta sem estado gravado em ops_care_transitions: projeção determinística (1º contato em 48 h, destino = UBS)."""
    discharged = _ts(r["discharged_at"], "discharged_at")
    status = "WAITING_CARE_PLAN" if not plan or plan["status"] == "DRAFT" else "ACTIVE_POST_DISCHARGE"
    return {
        "transition_id": f"{r['hospitalization_id']}:transicao", "status": status, "destination_health_unit_id": r["ubs_id"],
        "risk_score_at_discharge": None, "risk_level_at_discharge": None, "care_plan_id": plan["care_plan_id"] if plan else None,
        "responsible_professional_id": None, "first_contact_deadline_at": _iso(discharged + POST_DISCHARGE_FIRST_CONTACT),
        "first_contact_at": None, "counterreferral_status": "PENDING", "completed_at": None, "demo_seed": False, "version": 1,
        "created_at": _iso(discharged), "updated_at": _iso(r["updated_at"]),
    }


def _hospital_label(value: Any) -> Optional[str]:
    """Só o rótulo do hospital (não clínico) sai do JSON cifrado da admissão; motivo e diagnósticos ficam no Core."""
    if not value:
        return None
    try:
        from src.acs.records import _open_json
        label = _open_json(value, "acs_hospitalization.admission").get("hospital_label")
    except Exception:  # sem chave/registro ilegível: não expõe nada
        return None
    return label.strip()[:160] if isinstance(label, str) and label.strip() else None


def list_transitions(territories: Sequence[TerritoryScope], limit: int = 50, offset: int = 0, *,
                     hospitalization_id: Optional[str] = None):
    """Episódios de internação do app do ACS (acs_hospitalizations, 011) + transição de cuidado pós-alta
    (estado em ops_care_transitions, 010; sem estado gravado → projeção determinística)."""
    from sqlalchemy import bindparam, text

    scopes = list(territories)
    if not scopes:
        return [], 0
    params: Dict[str, Any] = {}
    where = " WHERE " + _territory_where("h", scopes, params)
    if hospitalization_id:
        where += " AND h.hospitalization_id = :hid"
        params["hid"] = hospitalization_id
    t_cols = ", ".join(f"t.{c} AS t_{c}" for c in (
        "transition_id", "status", "destination_health_unit_id", "risk_score_at_discharge", "risk_level_at_discharge",
        "care_plan_id", "responsible_professional_id", "first_contact_deadline_at", "first_contact_at",
        "counterreferral_status", "completed_at", "source", "seed_tag", "version", "created_at", "updated_at"))
    h_cols = ", ".join(f"h.{c.strip()}" for c in _HOSP_SELECT.split(","))
    try:
        with _engine().connect() as conn:
            if not _table_exists(conn, "acs_hospitalizations"):
                return [], 0
            total, rows = _paged(
                conn, f"SELECT COUNT(*) FROM acs_hospitalizations h{where}",
                f"SELECT {h_cols}, {t_cols}, {_PATIENT_COLS} FROM acs_hospitalizations h "
                "LEFT JOIN ops_care_transitions t ON t.hospitalization_id = h.hospitalization_id "
                f"LEFT JOIN enrollments e ON e.patient_id = h.patient_id{where} "
                "ORDER BY h.updated_at DESC, h.hospitalization_id ASC LIMIT :limit OFFSET :offset", params, limit, offset)
            t_events = _events(conn, "CARE_TRANSITION", [r["t_transition_id"] for r in rows if r["t_transition_id"]])
            patients = sorted({r["patient_id"] for r in rows})
            history: Dict[str, List[Dict[str, Any]]] = {}
            if patients:
                stmt = text("SELECT hospitalization_id, patient_id, admitted_at, discharged_at FROM acs_hospitalizations "
                            "WHERE patient_id IN :ids AND discharged_at IS NOT NULL").bindparams(bindparam("ids", expanding=True))
                for p in conn.execute(stmt, {"ids": patients}).mappings():
                    history.setdefault(p["patient_id"], []).append(dict(p))
            pending = [r["hospitalization_id"] for r in rows if r["status"] == "DISCHARGED" and not r["t_transition_id"]]
            plans: Dict[str, Dict[str, Any]] = {}
            if pending and _table_exists(conn, "wa_care_plans"):
                stmt = text("SELECT care_plan_id, status, hospitalization_id, updated_at FROM wa_care_plans WHERE hospitalization_id IN :ids "
                            "ORDER BY updated_at DESC, care_plan_id ASC").bindparams(bindparam("ids", expanding=True))
                for p in conn.execute(stmt, {"ids": pending}).mappings():
                    plans.setdefault(p["hospitalization_id"], dict(p))
    except OperationalDbUnavailable:
        raise
    except Exception as exc:
        logger.warning("Falha ao listar transições: %s", type(exc).__name__)
        raise OperationalDbUnavailable(type(exc).__name__) from exc
    items = []
    for r in rows:
        hid, admitted = r["hospitalization_id"], _ts(r["admitted_at"], "admitted_at")
        # Reinternação: alta anterior do mesmo paciente até 30 dias antes desta admissão (derivado, não informado).
        previous = None
        for p in history.get(r["patient_id"], []):
            dis = _ts(p["discharged_at"], "discharged_at")
            if p["hospitalization_id"] != hid and dis <= admitted and admitted - dis <= READMISSION_WINDOW and (previous is None or dis > previous[1]):
                previous = (p["hospitalization_id"], dis)
        transition = None
        if r["t_transition_id"]:
            transition = {
                "transition_id": r["t_transition_id"], "status": r["t_status"],
                "destination_health_unit_id": r["t_destination_health_unit_id"],
                "risk_score_at_discharge": r["t_risk_score_at_discharge"], "risk_level_at_discharge": r["t_risk_level_at_discharge"],
                "care_plan_id": r["t_care_plan_id"], "responsible_professional_id": r["t_responsible_professional_id"],
                "first_contact_deadline_at": _iso(r["t_first_contact_deadline_at"]), "first_contact_at": _iso(r["t_first_contact_at"]),
                "counterreferral_status": r["t_counterreferral_status"], "completed_at": _iso(r["t_completed_at"]),
                "demo_seed": bool(r["t_seed_tag"]), "version": int(r["t_version"] or 1),
                "created_at": _iso(r["t_created_at"]), "updated_at": _iso(r["t_updated_at"]),
            }
        elif r["status"] == "DISCHARGED":
            transition = _derived_transition(r, plans.get(hid))
        events = [{"event_id": f"{hid}:admission", "action": "ADMISSION_RECORDED", "source": "ACS_APP", "demo_seed": False, "at": _iso(r["admitted_at"])}]
        if r["discharged_at"] is not None:
            events.append({"event_id": f"{hid}:discharge", "action": "DISCHARGE_RECORDED", "source": "ACS_APP", "demo_seed": False, "at": _iso(r["discharged_at"])})
        items.append({
            "hospitalization_id": hid, "patient_id": r["patient_id"], "municipality_id": r["municipality_id"],
            "ubs_id": r["ubs_id"], "microarea_id": r["microarea_id"], "facility_id": None, "facility_name": _hospital_label(r["admission"]),
            "outside_municipality": None, "admitted_at": _iso(r["admitted_at"]), "discharged_at": _iso(r["discharged_at"]), "status": r["status"],
            "previous_hospitalization_id": previous[0] if previous else None, "readmission_flag": previous is not None,
            "origin_alert_id": None, "source": "ACS_APP", "demo_seed": bool(r["t_seed_tag"]),
            "version": int(r["version"] or 1), "created_at": _iso(r["created_at"]), "updated_at": _iso(r["updated_at"]),
            "events": events + (t_events.get(r["t_transition_id"], []) if r["t_transition_id"] else []),
            "transition": transition, "patient": _patient(r, r["patient_id"]),
        })
    return items, total


def _open_item_text(value: Any, aad: str) -> Optional[str]:
    """Texto do item cifrado (enc1:) aberto só para a leitura autorizada; falha de chave = None (nunca o cifrado)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        from app.security import field_crypto  # type: ignore
    except ImportError:
        return None if value.startswith("enc1:") else value
    try:
        opened = field_crypto.open_text(value, aad=aad)
    except Exception:
        return None
    return opened if isinstance(opened, str) and not opened.startswith("enc1:") else None


def _appointment_view(it: Dict[str, Any]) -> Dict[str, Any]:
    """Consulta/visita registrada pela Central (015): estado, data/hora, texto de quando e local (abertos)."""
    item_id = it["care_plan_item_id"]
    return {
        "event_state": it.get("event_state"),
        "event_revision": int(it.get("event_revision") or 0),
        "event_scheduled_at": _iso(it.get("event_scheduled_at")),
        "event_when_text": _open_item_text(it.get("event_when_enc"), f"wa_care_plan_items.event_when:{item_id}"),
        "event_location": _open_item_text(it.get("event_location_enc"), f"wa_care_plan_items.event_location:{item_id}"),
    }


def _patient_ref(patient_id: str) -> str:
    """Mesmo pseudônimo de wa_care_plans (índice cego bi1. quando a R8 está ativa)."""
    try:
        from app.services.whatsapp_care import patient_ref
    except ImportError:  # monorepo sem pacote secure: sem R8, patient_ref = patient_id
        return patient_id
    return patient_ref(patient_id)


def list_care_plans(territories: Sequence[TerritoryScope], limit: int = 50, offset: int = 0, *,
                    care_plan_id: Optional[str] = None):
    """Planos de cuidado (wa_care_plans, 008) dos pacientes cadastrados no território."""
    from sqlalchemy import bindparam, text

    scopes = list(territories)
    if not scopes:
        return [], 0
    params: Dict[str, Any] = {}
    where = _territory_where("e", scopes, params)
    try:
        with _engine().connect() as conn:
            enrolled = conn.execute(
                text(f"SELECT e.patient_id, e.microarea_id AS e_microarea_id, {_PATIENT_COLS} FROM enrollments e WHERE {where} "
                     f"ORDER BY e.patient_id LIMIT {MAX_SCOPED_PATIENTS + 1}"), params
            ).mappings().fetchall()
            if len(enrolled) > MAX_SCOPED_PATIENTS:
                raise OperationalDbUnavailable("território grande demais para a leitura de planos")
            by_ref = {_patient_ref(r["patient_id"]): dict(r) for r in enrolled}
            if not by_ref:
                return [], 0
            q = {"refs": list(by_ref)}
            extra = ""
            if care_plan_id:
                extra = " AND p.care_plan_id = :cid"
                q["cid"] = care_plan_id
            total = int(conn.execute(
                text(f"SELECT COUNT(*) FROM wa_care_plans p WHERE p.patient_ref IN :refs{extra}").bindparams(bindparam("refs", expanding=True)), q
            ).scalar_one())
            plans = conn.execute(
                text("SELECT p.care_plan_id, p.patient_ref, p.origin, p.status, p.hospitalization_id, p.transition_id, p.plan_version, "
                     "p.responsible_professional_id, p.created_by, p.created_at, p.updated_at FROM wa_care_plans p "
                     f"WHERE p.patient_ref IN :refs{extra} ORDER BY p.updated_at DESC, p.care_plan_id ASC LIMIT :limit OFFSET :offset"
                     ).bindparams(bindparam("refs", expanding=True)),
                dict(q, limit=int(limit), offset=int(offset)),
            ).mappings().fetchall()
            ids = [p["care_plan_id"] for p in plans]
            items_by_plan: Dict[str, List[Dict[str, Any]]] = {i: [] for i in ids}
            if ids:
                with_appointments = appointment_schema_ready_conn(conn)
                extra_cols = (", event_when_enc, event_scheduled_at, event_location_enc, event_state, event_revision"
                              if with_appointments else "")
                for it in conn.execute(
                    text("SELECT care_plan_item_id, care_plan_id, care_type, status, official_event_id, event_confirmed_at, updated_at"
                         f"{extra_cols} FROM wa_care_plan_items WHERE care_plan_id IN :ids ORDER BY care_plan_item_id"
                         ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": ids},
                ).mappings().fetchall():
                    item = {
                        "care_plan_item_id": it["care_plan_item_id"], "care_type": it["care_type"], "status": it["status"],
                        "official_event_id": it["official_event_id"], "event_confirmed_at": _iso(it["event_confirmed_at"]),
                        "updated_at": _iso(it["updated_at"]),
                    }
                    if with_appointments:
                        item.update(_appointment_view(it))
                    items_by_plan[it["care_plan_id"]].append(item)
            meds_by_plan: Dict[str, List[Dict[str, Any]]] = {i: [] for i in ids}
            if ids and _table_exists(conn, "wa_care_medications"):
                # Só metadados (referência oficial, status, se necessário); a instrução ao paciente (cifrada) nunca sai.
                for m in conn.execute(
                    text("SELECT medication_entry_id, care_plan_id, official_orientation_ref, as_needed, status, instruction_version, updated_at "
                         "FROM wa_care_medications WHERE care_plan_id IN :ids ORDER BY medication_entry_id").bindparams(bindparam("ids", expanding=True)),
                    {"ids": ids},
                ).mappings().fetchall():
                    meds_by_plan[m["care_plan_id"]].append({
                        "medication_entry_id": m["medication_entry_id"], "official_orientation_ref": m["official_orientation_ref"],
                        "as_needed": bool(m["as_needed"]), "status": m["status"], "instruction_version": int(m["instruction_version"] or 1),
                        "updated_at": _iso(m["updated_at"]),
                    })
            events = _events(conn, "CARE_PLAN", ids) if schema_ready_conn(conn) else {i: [] for i in ids}
    except OperationalDbUnavailable:
        raise
    except Exception as exc:
        logger.warning("Falha ao listar planos de cuidado: %s", type(exc).__name__)
        raise OperationalDbUnavailable(type(exc).__name__) from exc
    out = []
    for p in plans:
        e = by_ref[p["patient_ref"]]
        out.append({
            "care_plan_id": p["care_plan_id"], "patient_id": e["patient_id"], "municipality_id": e["e_municipality_id"],
            "ubs_id": e["e_ubs_id"], "microarea_id": e["e_microarea_id"], "origin": p["origin"], "status": p["status"],
            "hospitalization_id": p["hospitalization_id"], "transition_id": p["transition_id"], "version": int(p["plan_version"] or 1),
            "responsible_professional_id": p["responsible_professional_id"], "created_by": p["created_by"],
            "created_at": _iso(p["created_at"]), "updated_at": _iso(p["updated_at"]),
            "items": items_by_plan.get(p["care_plan_id"], []), "medications": meds_by_plan.get(p["care_plan_id"], []),
            "events": events.get(p["care_plan_id"], []),
            "patient": _patient(e, e["patient_id"]),
        })
    return out, total


def schema_ready_conn(conn) -> bool:
    from sqlalchemy import text

    dialect = (conn.engine.dialect.name or "").lower()
    query = (
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ops_record_events'"
        if dialect == "sqlite"
        else "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = 'ops_record_events'"
    )
    return conn.execute(text(query)).fetchone() is not None


def record_care_plan_event(care_plan_id: str, action: str, *, actor: str, source: str, seed_tag: Optional[str] = None,
                           at: Optional[datetime] = None, engine=None) -> None:
    """Trilha dos planos (wa_care_plans não tem histórico próprio)."""
    engine = engine or _engine()
    with engine.begin() as conn:
        _event(conn, "CARE_PLAN", _id(care_plan_id, "care_plan_id"), _id(action, "action"), _id(actor, "actor"),
               _one_of(source, SOURCES, "source"), seed_tag, at or utcnow())
