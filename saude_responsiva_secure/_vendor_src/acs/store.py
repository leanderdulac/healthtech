"""Persistência da API do ACS (PostgreSQL operacional; SQLite nos testes).

Regras fixas deste módulo:
- autorização territorial entra no WHERE ANTES de LIMIT/OFFSET e do COUNT;
- todo comando mutável passa por `run_idempotent` (chave por ator + Idempotency-Key)
  na MESMA transação da escrita;
- auditoria em `acs_audit_events` com referências em hash; nada de PHI em log;
- campos de cadastro e relatório de visita são cifrados (R8) quando a chave existe.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import (
    Any,
)

from src.acs.auth import AcsPrincipal, Territory
from src.acs.medication_schedule import public_medication, seal_medication
from src.ops.operational_patients import (
    OperationalDbUnavailable,
    _row_to_patient,
    get_engine,
)

logger = logging.getLogger(__name__)

IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
TERRITORY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
VISIT_KINDS = ("ROUTINE", "FOLLOW_UP", "DEVICE_INSTALLATION", "POST_DISCHARGE")
UTC = timezone.utc  # datetime.UTC só existe no Python 3.11+; a CI também roda 3.10
VISIT_OUTCOMES = ("COMPLETED", "PATIENT_ABSENT", "REFUSED", "RESCHEDULE_REQUESTED")

_PATIENT_COLUMNS = (
    "patient_id, display_name, phone, caregiver_phone, programs, diseases, "
    "isolation_social, is_demo, municipality_id, ubs_id, microarea_id, registry_version, "
    "created_at, updated_at"
)
_PATIENT_ORDER = "ORDER BY updated_at DESC, patient_id ASC"
_VISIT_COLUMNS = (
    "visit_id, patient_id, municipality_id, ubs_id, microarea_id, scheduled_for, kind, status, "
    "started_at, completed_at, outcome, report, version, created_at, updated_at"
)


class AcsError(Exception):
    def __init__(self, status: int, code: str, extra: dict[str, Any] | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra = extra or {}


# ------------------------------------------------------------------ infraestrutura


def _engine():
    engine = get_engine()
    if engine is None:
        raise AcsError(503, "ACS_STORE_UNAVAILABLE")
    return engine


def _dialect(conn) -> str:
    return conn.engine.dialect.name if hasattr(conn, "engine") else "postgresql"


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _ts(conn, value: datetime | None = None) -> Any:
    value = value or _now()
    return value.isoformat() if _dialect(conn) == "sqlite" else value


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _list_param(conn, values: Sequence[str]) -> Any:
    return json.dumps(list(values)) if _dialect(conn) == "sqlite" else list(values)


def ref_hash(kind: str, value: str) -> str:
    """Referência opaca para auditoria/log (nunca o identificador cru)."""
    return f"{kind}_" + hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()[:24]


def _crypto():
    try:
        from app.security import field_crypto  # type: ignore
    except Exception:
        return None
    try:
        return field_crypto if field_crypto.is_enabled() else None
    except Exception:
        return None


def _seal(value: str | None, aad: str) -> str | None:
    if value is None:
        return None
    crypto = _crypto()
    return crypto.seal_text(value, aad=aad) if crypto else value


def _open(value: Any, aad: str) -> Any:
    if isinstance(value, str) and value.startswith("enc1:"):
        crypto = _crypto()
        if crypto is None:
            raise AcsError(503, "ACS_FIELD_CRYPTO_UNAVAILABLE")
        return crypto.open_text(value, aad=aad)
    return value


def _rows(result) -> list[dict[str, Any]]:
    return [dict(r._mapping) for r in result.fetchall()]


# ------------------------------------------------------------------ auditoria


def _audit(conn, actor_ref: str, action: str, resource_type: str, resource_ref: str | None, outcome: str) -> None:
    from sqlalchemy import text

    conn.execute(
        text(
            "INSERT INTO acs_audit_events (event_id, occurred_at, actor_ref, action, resource_type, resource_ref, outcome) "
            "VALUES (:id, :at, :actor, :action, :rtype, :rref, :outcome)"
        ),
        {
            "id": str(uuid.uuid4()),
            "at": _ts(conn),
            "actor": actor_ref,
            "action": action,
            "rtype": resource_type,
            "rref": resource_ref,
            "outcome": outcome,
        },
    )
    logger.info(
        "acs_audit action=%s outcome=%s actor=%s resource=%s",
        action, outcome, actor_ref[:12], (resource_ref or "-")[:20],
    )


def audit_standalone(actor_ref: str, action: str, resource_type: str, resource_ref: str | None, outcome: str) -> None:
    with _engine().begin() as conn:
        _audit(conn, actor_ref, action, resource_type, resource_ref, outcome)


# ------------------------------------------------------------------ lotação (território)


def _clean_territory(municipality_id: str, ubs_id: str, microarea_id: str) -> Territory:
    values = [str(v or "").strip() for v in (municipality_id, ubs_id, microarea_id)]
    if not all(TERRITORY_ID_RE.match(v) for v in values):
        raise AcsError(400, "ACS_TERRITORY_INVALID")
    return Territory(*values)


def load_assignments(actor_ref: str) -> tuple[Territory, ...]:
    from sqlalchemy import text

    try:
        with _engine().connect() as conn:
            rows = _rows(conn.execute(
                text(
                    "SELECT municipality_id, ubs_id, microarea_id FROM acs_assignments "
                    "WHERE actor_ref = :actor AND active = :active "
                    "ORDER BY municipality_id, ubs_id, microarea_id"
                ),
                {"actor": actor_ref, "active": True},
            ))
    except AcsError:
        raise
    except Exception as exc:
        logger.warning("acs_store assignments_unavailable type=%s", type(exc).__name__)
        raise AcsError(503, "ACS_STORE_UNAVAILABLE") from exc
    out = []
    for r in rows:
        try:
            out.append(_clean_territory(r["municipality_id"], r["ubs_id"], r["microarea_id"]))
        except AcsError:
            continue  # linha inválida nunca amplia acesso
    return tuple(out)


def set_assignments(actor_ref: str, territories: Iterable[Mapping[str, str]], admin_ref: str) -> tuple[Territory, ...]:
    """Admin: substitui a lotação ativa do ator (desativa as anteriores)."""
    cleaned = []
    for t in territories:
        cleaned.append(_clean_territory(t.get("municipality_id", ""), t.get("ubs_id", ""), t.get("microarea_id", "")))
    unique = tuple(dict.fromkeys(cleaned))
    with _engine().begin() as conn:
        return set_assignments_conn(conn, actor_ref, unique, admin_ref)


def set_assignments_conn(conn, actor_ref: str, unique: Sequence[Territory], admin_ref: str) -> tuple[Territory, ...]:
    """Mesma regra de `set_assignments`, dentro de uma transação já aberta."""
    from sqlalchemy import text

    unique = tuple(dict.fromkeys(unique))
    now = _ts(conn)
    conn.execute(
        text("UPDATE acs_assignments SET active = :off, updated_at = :now WHERE actor_ref = :actor"),
        {"off": False, "now": now, "actor": actor_ref},
    )
    for t in unique:
        updated = conn.execute(
            text(
                "UPDATE acs_assignments SET active = :on, updated_at = :now "
                "WHERE actor_ref = :actor AND municipality_id = :m AND ubs_id = :u AND microarea_id = :a"
            ),
            {"on": True, "now": now, "actor": actor_ref, "m": t.municipality_id, "u": t.ubs_id, "a": t.microarea_id},
        )
        if not updated.rowcount:
            conn.execute(
                text(
                    "INSERT INTO acs_assignments (actor_ref, municipality_id, ubs_id, microarea_id, active, created_at, updated_at) "
                    "VALUES (:actor, :m, :u, :a, :on, :now, :now)"
                ),
                {"actor": actor_ref, "m": t.municipality_id, "u": t.ubs_id, "a": t.microarea_id, "on": True, "now": now},
            )
    _audit(conn, admin_ref, "admin.assignments.set", "acs_assignment", actor_ref, "ok")
    return unique


def _territory_where(principal: AcsPrincipal, prefix: str = "") -> tuple[str, dict[str, Any]]:
    """OR das lotações; sempre presente (principal sem lotação nunca chega aqui)."""
    if getattr(principal, "clinic_wide", False):
        return "1 = 1", {}
    if not principal.assignments:
        return "1 = 0", {}
    parts, params = [], {}
    for i, t in enumerate(principal.assignments):
        parts.append(f"({prefix}municipality_id = :tm{i} AND {prefix}ubs_id = :tu{i} AND {prefix}microarea_id = :ta{i})")
        params.update({f"tm{i}": t.municipality_id, f"tu{i}": t.ubs_id, f"ta{i}": t.microarea_id})
    return "(" + " OR ".join(parts) + ")", params


# ------------------------------------------------------------------ idempotência


def payload_fingerprint(operation: str, payload: Any) -> str:
    body = json.dumps({"op": operation, "payload": payload}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass
class CommandResult:
    status: int
    body: dict[str, Any]
    replayed: bool = False


def run_idempotent(
    principal: AcsPrincipal,
    idempotency_key: str | None,
    operation: str,
    payload: Any,
    execute: Callable[[Any], tuple[int, dict[str, Any]]],
) -> CommandResult:
    """Executa `execute(conn)` uma única vez por (ator, Idempotency-Key).

    - mesma chave + mesmo conteúdo => devolve a resposta gravada (replayed=True);
    - mesma chave + conteúdo diferente => 409 ACS_IDEMPOTENCY_KEY_REUSED;
    - erro em `execute` desfaz a escrita E a reserva da chave (cliente pode corrigir e repetir).
    """
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    key = (idempotency_key or "").strip()
    if not IDEMPOTENCY_KEY_RE.match(key):
        raise AcsError(400, "ACS_IDEMPOTENCY_KEY_REQUIRED")
    fingerprint = payload_fingerprint(operation, payload)
    engine = _engine()

    def _replay(conn) -> CommandResult | None:
        row = conn.execute(
            text(
                "SELECT operation, request_fingerprint, status_code, response FROM acs_idempotency "
                "WHERE actor_ref = :actor AND idem_key = :key"
            ),
            {"actor": principal.actor_ref, "key": key},
        ).fetchone()
        if row is None:
            return None
        m = dict(row._mapping)
        if m["operation"] != operation or m["request_fingerprint"] != fingerprint:
            raise AcsError(409, "ACS_IDEMPOTENCY_KEY_REUSED")
        body = json.loads(_open(m["response"], "acs_idempotency.response"))
        return CommandResult(status=int(m["status_code"]), body=body, replayed=True)

    with engine.connect() as conn:
        existing = _replay(conn)
    if existing:
        return existing

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO acs_idempotency (actor_ref, idem_key, operation, request_fingerprint, status_code, response, created_at) "
                    "VALUES (:actor, :key, :op, :fp, 0, '', :now)"
                ),
                {"actor": principal.actor_ref, "key": key, "op": operation, "fp": fingerprint, "now": _ts(conn)},
            )
            status_code, body = execute(conn)
            conn.execute(
                text(
                    "UPDATE acs_idempotency SET status_code = :status, response = :resp "
                    "WHERE actor_ref = :actor AND idem_key = :key"
                ),
                {
                    "status": status_code,
                    "resp": _seal(json.dumps(body, default=str, separators=(",", ":")), "acs_idempotency.response"),
                    "actor": principal.actor_ref,
                    "key": key,
                },
            )
            return CommandResult(status=status_code, body=body)
    except IntegrityError:
        # Corrida: outra requisição com a mesma chave confirmou antes.
        with engine.connect() as conn:
            existing = _replay(conn)
        if existing:
            return existing
        raise AcsError(409, "ACS_COMMAND_IN_PROGRESS")


# ------------------------------------------------------------------ pacientes


def _patient_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    patient = _row_to_patient(row)
    patient["microarea_id"] = row.get("microarea_id")
    patient["registry_version"] = int(row.get("registry_version") or 1)
    # Campos cadastrais (migração 016): só no detalhe (a lista não os seleciona), abertos aqui.
    for f in REGISTRY_TEXT_FIELDS:
        if f in row:
            patient[f] = _open(row[f], f"enrollment.{f}")
    # Nome do cuidador e medicamentos (migração 018): lista, detalhe e respostas de criar/editar.
    if "caregiver_name" in row:
        patient["caregiver_name"] = _open(row["caregiver_name"], "enrollment.caregiver_name")
    if "medications" in row:
        patient["medications"] = _open_medications(row["medications"])
    if "whatsapp_reminders_opt_in" in row:
        patient["whatsapp_reminders_opt_in"] = _open_opt_in(row["whatsapp_reminders_opt_in"])
    if "archived_at" in row or "archive_reason" in row:
        archived_at = row.get("archived_at")
        patient["archived"] = archived_at is not None and archived_at != ""
        patient["archived_at"] = _iso(archived_at) if archived_at not in (None, "") else None
        reason = row.get("archive_reason")
        patient["archive_reason"] = (str(reason).strip() or None) if patient["archived"] and reason else None
    return patient


# ------------------------------------------------------------------ cadastro ampliado (migração 016)

# Dados pessoais opcionais do cadastro. CNS NÃO entra (decisão do Leandro, 16/12/2026): só CPF.
REGISTRY_TEXT_FIELDS = ("cpf", "mother_name", "birth_date", "sex", "address", "record_number", "functional_status")
_REGISTRY_COLUMNS = REGISTRY_TEXT_FIELDS + ("cpf_bidx",)
_ENROLLMENT_HAS_REGISTRY: dict[str, bool] = {}


def _enrollments_have_registry(conn) -> bool:
    """True quando enrollments já tem as colunas da migração 016 (cache por engine)."""
    from sqlalchemy import inspect

    key = str(conn.engine.url)
    if key not in _ENROLLMENT_HAS_REGISTRY:
        try:
            cols = {c["name"] for c in inspect(conn).get_columns("enrollments")}
        except Exception:  # noqa: BLE001  # pragma: no cover
            return False
        _ENROLLMENT_HAS_REGISTRY[key] = all(c in cols for c in _REGISTRY_COLUMNS)
    return _ENROLLMENT_HAS_REGISTRY[key]


def _patient_select(conn) -> str:
    columns = _patient_list_select(conn)
    if _enrollments_have_registry(conn):
        columns += ", " + ", ".join(REGISTRY_TEXT_FIELDS)
    return columns


def _patient_list_select(conn) -> str:
    """Lista: colunas mínimas + cuidador/medicamentos (018). Campos cadastrais da 016 só no detalhe."""
    columns = _PATIENT_COLUMNS
    if _enrollments_have_care(conn):
        columns += ", " + ", ".join(CARE_COLUMNS)
    if _enrollments_have_opt_in(conn):
        columns += ", whatsapp_reminders_opt_in"
    if _enrollments_have_archive(conn):
        columns += ", archived_at, archive_reason"
    return columns


# ------------------------------------------------------------------ cuidador e medicamentos (migração 018)

CARE_COLUMNS = ("caregiver_name", "medications")
_ENROLLMENT_HAS_CARE: dict[str, bool] = {}


def _enrollments_have_care(conn) -> bool:
    """True quando enrollments já tem as colunas da migração 018 (cache por engine)."""
    from sqlalchemy import inspect

    key = str(conn.engine.url)
    if key not in _ENROLLMENT_HAS_CARE:
        try:
            cols = {c["name"] for c in inspect(conn).get_columns("enrollments")}
        except Exception:  # noqa: BLE001  # pragma: no cover
            return False
        _ENROLLMENT_HAS_CARE[key] = all(c in cols for c in CARE_COLUMNS)
    return _ENROLLMENT_HAS_CARE[key]


def _open_medications(value: Any) -> list[dict[str, str]] | None:
    """Abre o JSON cifrado de medications; NULL (nunca informado) continua None."""
    if value is None:
        return None
    raw = _open(value, "enrollment.medications")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    out: list[dict[str, Any]] = []
    for item in parsed:
        if isinstance(item, Mapping):
            out.append(public_medication(item))
    return out


def _seal_medications(value: Any) -> str | None:
    if value is None:
        return None
    items = [seal_medication(m) for m in value]
    return _seal(json.dumps(items, ensure_ascii=False, separators=(",", ":")), "enrollment.medications")


_ENROLLMENT_HAS_OPT_IN: dict[str, bool] = {}


def _enrollments_have_opt_in(conn) -> bool:
    from sqlalchemy import inspect

    key = str(conn.engine.url)
    if key not in _ENROLLMENT_HAS_OPT_IN:
        try:
            cols = {c["name"] for c in inspect(conn).get_columns("enrollments")}
        except Exception:  # noqa: BLE001
            return False
        _ENROLLMENT_HAS_OPT_IN[key] = "whatsapp_reminders_opt_in" in cols
    return _ENROLLMENT_HAS_OPT_IN[key]


def _open_opt_in(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    raw = _open(value, "enrollment.whatsapp_reminders_opt_in")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    role = parsed.get("recipient_role")
    evidence = parsed.get("evidence")
    return {
        "granted": bool(parsed.get("granted")),
        "recipient_role": role if role in {"PATIENT", "CAREGIVER", "BOTH"} else None,
        "evidence": str(evidence) if evidence else None,
    }


def _seal_opt_in(value: Any) -> str | None:
    if value is None:
        return None
    payload = {
        "granted": bool(value.get("granted")),
        "recipient_role": value.get("recipient_role"),
        "evidence": value.get("evidence"),
    }
    return _seal(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "enrollment.whatsapp_reminders_opt_in")


def cpf_blind_index(cpf: str) -> str:
    """Índice cego (HMAC) do CPF: acha duplicidade sem guardar nem consultar o CPF em claro."""
    crypto = _crypto()
    if crypto is not None:
        return crypto.blind_index(cpf, context="enrollment.cpf")
    # Sem chave (só desenvolvimento/testes): hash simples, nunca o CPF cru.
    return "sha:" + hashlib.sha256(f"enrollment.cpf|{cpf}".encode()).hexdigest()


def _enrollments_have_archive(conn) -> bool:
    from src.ops.operational_patients import enrollments_have_archive, ensure_archive_schema

    ensure_archive_schema(getattr(conn, "engine", None))
    return enrollments_have_archive(conn)


def _active_enrollment_clause(conn) -> str:
    return " AND archived_at IS NULL" if _enrollments_have_archive(conn) else ""


def _ensure_cpf_unique_in_territory(conn, cpf_bidx: str, territory: Territory, exclude_patient_id: str | None = None) -> None:
    from sqlalchemy import text

    sql = (
        "SELECT patient_id FROM enrollments WHERE cpf_bidx = :b AND municipality_id = :m "
        "AND ubs_id = :u AND microarea_id = :a"
    )
    sql += _active_enrollment_clause(conn)
    params: dict[str, Any] = {"b": cpf_bidx, "m": territory.municipality_id, "u": territory.ubs_id, "a": territory.microarea_id}
    if exclude_patient_id:
        sql += " AND patient_id <> :self"
        params["self"] = exclude_patient_id
    row = conn.execute(text(sql + " LIMIT 1"), params).fetchone()
    if row is not None:
        # O ACS já enxerga esse paciente (mesmo território): devolver o id evita cadastro em dobro.
        raise AcsError(409, "ACS_PATIENT_CPF_DUPLICATE", {"existing_patient_id": row[0]})


def list_patients(principal: AcsPrincipal, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    from sqlalchemy import text

    where, params = _territory_where(principal)
    try:
        with _engine().connect() as conn:
            where = f"({where}){_active_enrollment_clause(conn)}"
            total = int(conn.execute(text(f"SELECT COUNT(*) FROM enrollments WHERE {where}"), params).scalar_one())
            rows = _rows(conn.execute(
                text(f"SELECT {_patient_list_select(conn)} FROM enrollments WHERE {where} {_PATIENT_ORDER} LIMIT :limit OFFSET :offset"),
                {**params, "limit": int(limit), "offset": int(offset)},
            ))
    except (AcsError, OperationalDbUnavailable):
        raise
    except Exception as exc:
        logger.warning("acs_store list_patients_failed type=%s", type(exc).__name__)
        raise AcsError(503, "ACS_STORE_UNAVAILABLE") from exc
    items = [_patient_from_row(r) for r in rows]
    with _engine().connect() as conn:
        _attach_risk(conn, items)
    return items, total


def _visible_patient(conn, principal: AcsPrincipal, patient_id: str) -> dict[str, Any] | None:
    from sqlalchemy import text

    where, params = _territory_where(principal)
    row = conn.execute(
        text(f"SELECT {_patient_select(conn)} FROM enrollments WHERE patient_id = :pid AND {where}"),
        {**params, "pid": patient_id},
    ).fetchone()
    return dict(row._mapping) if row else None


def get_patient(principal: AcsPrincipal, patient_id: str) -> dict[str, Any]:
    with _engine().connect() as conn:
        row = _visible_patient(conn, principal, patient_id)
    if row is None:
        # 404 para "não existe" e "fora do território": não confirma existência.
        raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
    patient = _patient_from_row(row)
    with _engine().connect() as conn:
        _attach_detail_reads(conn, patient)
    return patient


_PATIENT_TEXT_FIELDS = ("display_name", "phone", "caregiver_phone")


def _patient_values(conn, data: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for f in _PATIENT_TEXT_FIELDS:
        if f in data:
            values[f] = _seal(data[f], f"enrollment.{f}") if data[f] is not None else None
    if "programs" in data:
        values["programs"] = _list_param(conn, data["programs"] or [])
    if "diseases" in data:
        values["diseases"] = _list_param(conn, [_seal(d, "enrollment.diseases") for d in (data["diseases"] or [])])
    if "isolation_social" in data:
        values["isolation_social"] = bool(data["isolation_social"])
    care = [f for f in CARE_COLUMNS if f in data]
    if care:
        if not _enrollments_have_care(conn):
            if any(data[f] is not None for f in care):
                # Falha fechada: nunca descartar em silêncio o que o ACS digitou.
                raise AcsError(503, "ACS_CARE_SCHEMA_MISSING")
        else:
            if "caregiver_name" in data:
                raw = data["caregiver_name"]
                values["caregiver_name"] = _seal(str(raw), "enrollment.caregiver_name") if raw is not None else None
            if "medications" in data:
                values["medications"] = _seal_medications(data["medications"])
    if "whatsapp_reminders_opt_in" in data:
        if not _enrollments_have_opt_in(conn):
            if data["whatsapp_reminders_opt_in"] is not None:
                raise AcsError(503, "ACS_WHATSAPP_OPT_IN_SCHEMA_MISSING")
        else:
            values["whatsapp_reminders_opt_in"] = _seal_opt_in(data["whatsapp_reminders_opt_in"])
    registry = [f for f in REGISTRY_TEXT_FIELDS if f in data]
    if registry:
        if not _enrollments_have_registry(conn):
            if any(data[f] is not None for f in registry):
                # Falha fechada: nunca descartar em silêncio o que o ACS digitou.
                raise AcsError(503, "ACS_REGISTRY_SCHEMA_MISSING")
        else:
            for f in registry:
                raw = data[f]
                values[f] = _seal(str(raw), f"enrollment.{f}") if raw is not None else None
            if "cpf" in data:
                values["cpf_bidx"] = cpf_blind_index(data["cpf"]) if data["cpf"] else None
    return values


_ENROLLMENT_HAS_ID: dict[str, bool] = {}


def _enrollments_have_id_column(conn) -> bool:
    """O schema de produção de ``enrollments`` (dono: painel) tem ``id TEXT NOT NULL``
    sem DEFAULT, além de ``patient_id``. Sem preencher ``id`` o INSERT do cadastro
    falha com NOT NULL. Detecta a coluna (cache por engine) para continuar
    compatível com schemas que não a possuem."""
    from sqlalchemy import inspect

    key = str(conn.engine.url)
    if key not in _ENROLLMENT_HAS_ID:
        try:
            cols = {c["name"] for c in inspect(conn).get_columns("enrollments")}
        except Exception:  # noqa: BLE001  # pragma: no cover - introspecção indisponível
            return False
        _ENROLLMENT_HAS_ID[key] = "id" in cols
    return _ENROLLMENT_HAS_ID[key]


def create_patient(conn, principal: AcsPrincipal, data: Mapping[str, Any]) -> dict[str, Any]:
    from sqlalchemy import text

    territory = _clean_territory(data.get("municipality_id", ""), data.get("ubs_id", ""), data.get("microarea_id", ""))
    if not principal.covers(territory.municipality_id, territory.ubs_id, territory.microarea_id):
        raise AcsError(403, "ACS_TERRITORY_FORBIDDEN")
    patient_id = f"PAT-{uuid.uuid4().hex[:20].upper()}"
    now = _ts(conn)
    values = _patient_values(conn, data)
    if values.get("cpf_bidx"):
        _ensure_cpf_unique_in_territory(conn, values["cpf_bidx"], territory)
    values.update({
        "patient_id": patient_id,
        "is_demo": bool(data.get("is_demo", False)),
        "municipality_id": territory.municipality_id,
        "ubs_id": territory.ubs_id,
        "microarea_id": territory.microarea_id,
        "registry_version": 1,
        "created_at": now,
        "updated_at": now,
    })
    for f in ("programs", "diseases"):
        values.setdefault(f, _list_param(conn, []))
    values.setdefault("isolation_social", False)
    if _enrollments_have_id_column(conn):
        # Mesmo valor do patient_id (padrão das linhas já existentes em produção).
        values["id"] = patient_id
    cols = ", ".join(values)
    conn.execute(text(f"INSERT INTO enrollments ({cols}) VALUES ({', '.join(':' + c for c in values)})"), values)
    _audit(conn, principal.actor_ref, "patient.create", "patient", ref_hash("pat", patient_id), "ok")
    row = _visible_patient(conn, principal, patient_id)
    assert row is not None
    patient = _patient_from_row(row)
    if data.get("risk_input") is not None:
        _record_risk_assessment(conn, principal, patient, data["risk_input"])
    _attach_device_link(patient, principal, data.get("device_id"))
    _attach_detail_reads(conn, patient)
    return patient


def update_patient(conn, principal: AcsPrincipal, patient_id: str, expected_version: int, changes: Mapping[str, Any]) -> dict[str, Any]:
    from sqlalchemy import text

    current = _visible_patient(conn, principal, patient_id)
    if current is None:
        raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
    current_version = int(current.get("registry_version") or 1)
    if current_version != expected_version:
        raise AcsError(409, "ACS_REGISTRY_VERSION_CONFLICT", {"current": _patient_from_row(current)})
    values = _patient_values(conn, changes)
    if any(k in changes for k in ("municipality_id", "ubs_id", "microarea_id")):
        target = _clean_territory(
            changes.get("municipality_id", current["municipality_id"]),
            changes.get("ubs_id", current["ubs_id"]),
            changes.get("microarea_id", current["microarea_id"]),
        )
        if not principal.covers(target.municipality_id, target.ubs_id, target.microarea_id):
            raise AcsError(403, "ACS_TERRITORY_FORBIDDEN")
        values.update({"municipality_id": target.municipality_id, "ubs_id": target.ubs_id, "microarea_id": target.microarea_id})
    moved = any(k in changes for k in ("municipality_id", "ubs_id", "microarea_id"))
    if values.get("cpf_bidx") or (moved and _enrollments_have_registry(conn) and "cpf" not in changes):
        bidx = values.get("cpf_bidx")
        if bidx is None:
            cur = conn.execute(text("SELECT cpf_bidx FROM enrollments WHERE patient_id = :pid"), {"pid": patient_id}).fetchone()
            bidx = cur[0] if cur else None
        if bidx:
            terr = Territory(
                values.get("municipality_id", current["municipality_id"]),
                values.get("ubs_id", current["ubs_id"]),
                values.get("microarea_id", current["microarea_id"]),
            )
            _ensure_cpf_unique_in_territory(conn, bidx, terr, exclude_patient_id=patient_id)
    risk_only = changes.get("risk_input") is not None
    device_requested = _device_id_informed(changes.get("device_id")) if "device_id" in changes else False
    if not values and not risk_only and not device_requested:
        raise AcsError(400, "ACS_EMPTY_PATCH")
    if not values and not risk_only and device_requested:
        patient = _patient_from_row(current)
        _attach_device_link(patient, principal, changes.get("device_id"))
        _attach_detail_reads(conn, patient)
        return patient
    where, params = _territory_where(principal)
    sets = ", ".join(f"{c} = :{c}" for c in values)
    set_prefix = f"{sets}, " if sets else ""  # PATCH só com risk_input: só avança a versão
    result = conn.execute(
        text(
            f"UPDATE enrollments SET {set_prefix}registry_version = :next_version, updated_at = :now "
            f"WHERE patient_id = :pid AND registry_version = :expected AND {where}"
        ),
        {**values, **params, "pid": patient_id, "expected": expected_version, "next_version": expected_version + 1, "now": _ts(conn)},
    )
    if result.rowcount != 1:
        fresh = _visible_patient(conn, principal, patient_id)
        raise AcsError(409, "ACS_REGISTRY_VERSION_CONFLICT", {"current": _patient_from_row(fresh) if fresh else None})
    _audit(conn, principal.actor_ref, "patient.update", "patient", ref_hash("pat", patient_id), "ok")
    row = conn.execute(text(f"SELECT {_patient_select(conn)} FROM enrollments WHERE patient_id = :pid"), {"pid": patient_id}).fetchone()
    patient = _patient_from_row(dict(row._mapping))
    if changes.get("risk_input") is not None:
        _record_risk_assessment(conn, principal, patient, changes["risk_input"])
    if "device_id" in changes:
        _attach_device_link(patient, principal, changes.get("device_id"))
    else:
        patient["device_link"] = None
    _attach_detail_reads(conn, patient)
    return patient


def replace_patient_medications(patient_id: str, medications: list[dict[str, Any]], actor_ref: str) -> dict[str, Any]:
    """Atualiza só a lista de medicamentos (horários manuais da enfermagem)."""
    from sqlalchemy import text

    principal = AcsPrincipal(actor_ref=actor_ref, assignments=(), clinic_wide=True)
    with _engine().begin() as conn:
        if not _enrollments_have_care(conn):
            raise AcsError(503, "ACS_CARE_SCHEMA_MISSING")
        current = _visible_patient(conn, principal, patient_id)
        if current is None:
            raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
        expected = int(current.get("registry_version") or 1)
        conn.execute(
            text(
                "UPDATE enrollments SET medications = :meds, registry_version = :next_version, updated_at = :now "
                "WHERE patient_id = :pid AND registry_version = :expected"
            ),
            {
                "meds": _seal_medications(medications),
                "next_version": expected + 1,
                "now": _ts(conn),
                "pid": patient_id,
                "expected": expected,
            },
        )
        _audit(conn, actor_ref, "patient.medications.update", "patient", ref_hash("pat", patient_id), "ok")
    return get_patient(principal, patient_id)


def _device_id_informed(value: Any) -> bool:
    if value is None:
        return False
    return bool(str(value).strip())


def _attach_device_link(patient: dict[str, Any], principal: AcsPrincipal, raw_device_id: Any) -> None:
    """Vínculo opcional no cadastro/edição. Falha de relógio não desfaz o paciente."""
    if not _device_id_informed(raw_device_id):
        patient["device_link"] = None
        return
    patient["device_link"] = link_device_for_enrollment(
        patient_id=str(patient.get("patient_id") or ""),
        device_id=str(raw_device_id),
        created_by=f"acs:{principal.actor_ref[:16]}",
    )


def link_device_for_enrollment(*, patient_id: str, device_id: str, created_by: str) -> dict[str, Any]:
    """Mesmas regras de create_installation: não toma relógio de outro paciente.

    Não-bloqueante: devolve LINKED, CONFLICT ou INVALID.
    """
    from src.ops.device_patient_overrides import get_override, normalize_device_id, upsert_override

    key = normalize_device_id(device_id)
    if not key or len(key) > 128:
        return {"status": "INVALID", "device_id": key}
    try:
        existing = get_override(key)
        if existing and existing.get("patient_id") not in (None, patient_id):
            return {"status": "CONFLICT", "device_id": key}
        upsert_override(
            device_id=key,
            patient_id=patient_id,
            created_by=created_by,
            motivo="acs_enrollment",
        )
        return {"status": "LINKED", "device_id": key}
    except Exception:
        logger.warning("acs_store enrollment_device_link_failed")
        return {"status": "INVALID", "device_id": key}


def issue_link_code(
    principal: AcsPrincipal,
    patient_id: str,
    ttl_hours: Any = None,
    conn=None,
) -> dict[str, Any]:
    """Gera código curto para paciente visível, ativo e não arquivado."""
    from src.ops.patient_link_codes import LinkCodeError, generate_link_code

    if conn is not None:
        row = _visible_patient(conn, principal, patient_id)
        if row is None:
            raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
        patient = _patient_from_row(row)
    else:
        patient = get_patient(principal, patient_id)
    if patient.get("archived"):
        raise AcsError(410, "PATIENT_ARCHIVED")
    try:
        return generate_link_code(
            patient_id=patient_id,
            created_by=principal.actor_ref,
            ttl_hours=ttl_hours,
            conn=conn,
        )
    except LinkCodeError as exc:
        raise AcsError(exc.status, exc.code) from exc


# ------------------------------------------------------------------ risco e elegibilidade (migração 019)

_RISK_TABLE_EXISTS: dict[str, bool] = {}


def _risk_table_exists(conn) -> bool:
    from sqlalchemy import inspect

    key = str(conn.engine.url)
    if key not in _RISK_TABLE_EXISTS:
        try:
            exists = inspect(conn).has_table("acs_patient_risk_assessments")
        except Exception:  # noqa: BLE001  # pragma: no cover
            return False
        _RISK_TABLE_EXISTS[key] = bool(exists)
    return _RISK_TABLE_EXISTS[key]


def _record_risk_assessment(conn, principal: AcsPrincipal, patient: dict[str, Any], risk_input: Any) -> None:
    """Calcula no servidor e grava a avaliação oficial da versão atual do cadastro (histórico preservado)."""
    from sqlalchemy import text

    from src.acs.risk import RISK_RULE_VERSION, calculate_hospitalization_risk

    if not _risk_table_exists(conn):
        # Falha fechada: nunca descartar em silêncio os fatos enviados pelo ACS.
        raise AcsError(503, "ACS_RISK_SCHEMA_MISSING")
    facts = validate_risk_input_or_422(risk_input)
    result = calculate_hospitalization_risk(facts)
    assessment_id = f"RSK-{uuid.uuid4().hex[:20].upper()}"
    registry_version = int(patient.get("registry_version") or 1)
    official = {
        **result,
        "risk_rule_version": RISK_RULE_VERSION,
        "evaluated_at": _now().replace(tzinfo=UTC).isoformat().replace("+00:00", "Z"),
        "registry_version": registry_version,
        "assessment_id": assessment_id,
        "facts_source": "CLINIC_NURSING" if getattr(principal, "clinic_wide", False) else "ACS_TABLET",
    }
    conn.execute(
        text(
            "INSERT INTO acs_patient_risk_assessments (assessment_id, patient_id, registry_version, risk_rule_version, "
            "risk_input, assessment, facts_source, evaluated_by, evaluated_at, created_at) "
            "VALUES (:id, :pid, :ver, :rule, :inp, :asm, :src, :by, :at, :at)"
        ),
        {
            "id": assessment_id,
            "pid": patient["patient_id"],
            "ver": registry_version,
            "rule": RISK_RULE_VERSION,
            "inp": _seal(json.dumps(facts, separators=(",", ":")), f"acs_patient_risk.risk_input:{assessment_id}"),
            "asm": _seal(json.dumps(official, ensure_ascii=False, separators=(",", ":")), f"acs_patient_risk.assessment:{assessment_id}"),
            "src": "CLINIC_NURSING" if getattr(principal, "clinic_wide", False) else "ACS_TABLET",
            "by": principal.actor_ref,
            "at": _ts(conn),
        },
    )
    _audit(conn, principal.actor_ref, "patient.risk_assess", "patient", ref_hash("pat", patient["patient_id"]), "ok")


def validate_risk_input_or_422(value: Any) -> dict[str, Any]:
    from src.acs.risk import RiskInputError, validate_risk_input

    try:
        return validate_risk_input(value)
    except RiskInputError as exc:
        raise AcsError(422, "ACS_RISK_INPUT_INVALID") from exc


def _attach_risk(conn, patients: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Acrescenta risk_assessment (última avaliação oficial persistida; null se não houver ou sem a 019)."""
    from sqlalchemy import bindparam, text

    if not patients:
        return patients
    latest: dict[str, Any] = {}
    if _risk_table_exists(conn):
        stmt = text(
            "SELECT assessment_id, patient_id, assessment, evaluated_at FROM acs_patient_risk_assessments "
            "WHERE patient_id IN :ids ORDER BY evaluated_at ASC, registry_version ASC"
        ).bindparams(bindparam("ids", expanding=True))
        for row in conn.execute(stmt, {"ids": [p["patient_id"] for p in patients]}).fetchall():
            latest[row[1]] = (row[0], row[2])
    for p in patients:
        found = latest.get(p["patient_id"])
        if found is None:
            p["risk_assessment"] = None
            continue
        raw = _open(found[1], f"acs_patient_risk.assessment:{found[0]}")
        p["risk_assessment"] = json.loads(raw) if isinstance(raw, str) else raw
    return patients


def _attach_detail_reads(conn, patient: dict[str, Any]) -> dict[str, Any]:
    _attach_risk(conn, [patient])
    _attach_risk_input(conn, patient)
    _attach_linked_device(patient)
    return patient


def _attach_risk_input(conn, patient: dict[str, Any]) -> dict[str, Any]:
    """Últimos 17 fatos da Etapa 5; null se não houver avaliação ou sem a 019."""
    from sqlalchemy import text

    patient["risk_input"] = None
    if not patient.get("patient_id") or not _risk_table_exists(conn):
        return patient
    row = conn.execute(
        text(
            "SELECT assessment_id, risk_input FROM acs_patient_risk_assessments "
            "WHERE patient_id = :pid ORDER BY evaluated_at DESC, registry_version DESC LIMIT 1"
        ),
        {"pid": patient["patient_id"]},
    ).fetchone()
    if row is None:
        return patient
    raw = _open(row[1], f"acs_patient_risk.risk_input:{row[0]}")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return patient
    patient["risk_input"] = parsed if isinstance(parsed, dict) else None
    return patient


def _attach_linked_device(patient: dict[str, Any]) -> dict[str, Any]:
    from src.ops.device_link_reads import linked_device_id

    patient["linked_device_id"] = linked_device_id(str(patient.get("patient_id") or ""))
    return patient


# ------------------------------------------------------------------ agenda e visitas


def _visit_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    report = row.get("report")
    opened = None
    if report:
        opened = json.loads(_open(report, "acs_visit.report"))
    scheduled = row.get("scheduled_for")
    return {
        "visit_id": row["visit_id"],
        "patient_id": row["patient_id"],
        "municipality_id": row["municipality_id"],
        "ubs_id": row["ubs_id"],
        "microarea_id": row["microarea_id"],
        "scheduled_for": scheduled.isoformat() if hasattr(scheduled, "isoformat") else scheduled,
        "kind": row["kind"],
        "status": row["status"],
        "started_at": _iso(row.get("started_at")),
        "completed_at": _iso(row.get("completed_at")),
        "outcome": row.get("outcome"),
        "report": opened,
        "version": int(row.get("version") or 1),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def list_agenda(principal: AcsPrincipal, date_from: date, date_to: date, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    from sqlalchemy import text

    where, params = _territory_where(principal)
    params = {**params, "dfrom": date_from.isoformat(), "dto": date_to.isoformat()}
    clause = f"{where} AND scheduled_for >= :dfrom AND scheduled_for <= :dto"
    with _engine().connect() as conn:
        total = int(conn.execute(text(f"SELECT COUNT(*) FROM acs_visits WHERE {clause}"), params).scalar_one())
        rows = _rows(conn.execute(
            text(f"SELECT {_VISIT_COLUMNS} FROM acs_visits WHERE {clause} ORDER BY scheduled_for ASC, visit_id ASC LIMIT :limit OFFSET :offset"),
            {**params, "limit": int(limit), "offset": int(offset)},
        ))
    return [_visit_from_row(r) for r in rows], total


def _visible_visit(conn, principal: AcsPrincipal, visit_id: str) -> dict[str, Any] | None:
    from sqlalchemy import text

    where, params = _territory_where(principal)
    row = conn.execute(
        text(f"SELECT {_VISIT_COLUMNS} FROM acs_visits WHERE visit_id = :vid AND {where}"),
        {**params, "vid": visit_id},
    ).fetchone()
    return dict(row._mapping) if row else None


def create_visit(conn, principal: AcsPrincipal, patient_id: str, scheduled_for: date, kind: str) -> dict[str, Any]:
    from sqlalchemy import text

    if kind not in VISIT_KINDS:
        raise AcsError(400, "ACS_VISIT_KIND_INVALID")
    patient = _visible_patient(conn, principal, patient_id)
    if patient is None:
        raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
    visit_id = f"VIS-{uuid.uuid4().hex[:20].upper()}"
    now = _ts(conn)
    conn.execute(
        text(
            "INSERT INTO acs_visits (visit_id, patient_id, municipality_id, ubs_id, microarea_id, scheduled_for, kind, status, "
            "version, created_by, created_at, updated_at) VALUES "
            "(:vid, :pid, :m, :u, :a, :sched, :kind, 'SCHEDULED', 1, :actor, :now, :now)"
        ),
        {
            "vid": visit_id, "pid": patient_id, "m": patient["municipality_id"], "u": patient["ubs_id"],
            "a": patient["microarea_id"], "sched": scheduled_for.isoformat(), "kind": kind,
            "actor": principal.actor_ref, "now": now,
        },
    )
    _audit(conn, principal.actor_ref, "visit.create", "visit", ref_hash("vis", visit_id), "ok")
    return _visit_from_row(_visible_visit(conn, principal, visit_id) or {})


def _transition(conn, principal: AcsPrincipal, visit_id: str, allowed_from: Sequence[str], sets: dict[str, Any], action: str) -> dict[str, Any]:
    from sqlalchemy import text

    current = _visible_visit(conn, principal, visit_id)
    if current is None:
        raise AcsError(404, "ACS_VISIT_NOT_FOUND")
    if current["status"] not in allowed_from:
        raise AcsError(409, "ACS_VISIT_STATE_CONFLICT", {"status": current["status"]})
    where, params = _territory_where(principal)
    assignments = ", ".join(f"{k} = :set_{k}" for k in sets)
    result = conn.execute(
        text(
            f"UPDATE acs_visits SET {assignments}, version = version + 1, updated_at = :now "
            f"WHERE visit_id = :vid AND version = :version AND {where}"
        ),
        {**{f"set_{k}": v for k, v in sets.items()}, **params, "vid": visit_id, "version": current["version"], "now": _ts(conn)},
    )
    if result.rowcount != 1:
        raise AcsError(409, "ACS_VISIT_STATE_CONFLICT")
    _audit(conn, principal.actor_ref, action, "visit", ref_hash("vis", visit_id), "ok")
    return _visit_from_row(_visible_visit(conn, principal, visit_id) or {})


def start_visit(conn, principal: AcsPrincipal, visit_id: str) -> dict[str, Any]:
    return _transition(conn, principal, visit_id, ("SCHEDULED",), {"status": "IN_PROGRESS", "started_at": _ts(conn)}, "visit.start")


def complete_visit(conn, principal: AcsPrincipal, visit_id: str, outcome: str, report: Mapping[str, Any]) -> dict[str, Any]:
    if outcome not in VISIT_OUTCOMES:
        raise AcsError(400, "ACS_VISIT_OUTCOME_INVALID")
    sealed = _seal(json.dumps(dict(report), sort_keys=True, separators=(",", ":"), default=str), "acs_visit.report")
    return _transition(
        conn, principal, visit_id, ("SCHEDULED", "IN_PROGRESS"),
        {"status": "COMPLETED", "completed_at": _ts(conn), "outcome": outcome, "report": sealed},
        "visit.complete",
    )


# ------------------------------------------------------------------ instalação do VE30


def create_installation(conn, principal: AcsPrincipal, patient_id: str, device_id: str, visit_id: str | None) -> dict[str, Any]:
    """Vínculo relógio↔paciente feito pelo ACS (permissão própria, sem chave admin).

    Não toma aparelho já vinculado a OUTRO paciente: isso continua exigindo admin.
    """
    from sqlalchemy import text

    from src.ops import device_patient_overrides as overrides

    patient = _visible_patient(conn, principal, patient_id)
    if patient is None:
        raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
    key = overrides.normalize_device_id(device_id)
    if not key or len(key) > 128:
        raise AcsError(400, "ACS_DEVICE_ID_INVALID")
    if visit_id is not None and _visible_visit(conn, principal, visit_id) is None:
        raise AcsError(404, "ACS_VISIT_NOT_FOUND")
    existing = overrides.get_override(key)
    if existing and existing.get("patient_id") not in (None, patient_id):
        _audit(conn, principal.actor_ref, "device.install", "device", ref_hash("dev", key), "conflict")
        raise AcsError(409, "ACS_DEVICE_BOUND_TO_OTHER_PATIENT")
    installation_id = f"INS-{uuid.uuid4().hex[:20].upper()}"
    installed_at = _now()
    conn.execute(
        text(
            "INSERT INTO acs_device_installations (installation_id, patient_id, device_ref, device_id, visit_id, "
            "municipality_id, ubs_id, microarea_id, installed_at, installed_by) VALUES "
            "(:iid, :pid, :dref, :dev, :vid, :m, :u, :a, :at, :actor)"
        ),
        {
            "iid": installation_id, "pid": patient_id, "dref": ref_hash("dev", key),
            "dev": _seal(key, "acs_installation.device_id"), "vid": visit_id,
            "m": patient["municipality_id"], "u": patient["ubs_id"], "a": patient["microarea_id"],
            "at": _ts(conn, installed_at), "actor": principal.actor_ref,
        },
    )
    overrides.upsert_override(
        device_id=key, patient_id=patient_id, created_by=f"acs:{principal.actor_ref[:16]}", motivo="acs_installation",
    )
    _audit(conn, principal.actor_ref, "device.install", "device", ref_hash("dev", key), "ok")
    return {
        "installation_id": installation_id,
        "patient_id": patient_id,
        "visit_id": visit_id,
        "installed_at": installed_at.isoformat(),
        "first_reading": {"status": "AWAITING_FIRST_READING", "first_reading_at": None},
    }


def _default_reading_probe(patient_id: str) -> Mapping[str, Any] | None:
    try:
        from app.services import durable_readings  # type: ignore
    except Exception:
        return None
    try:
        return durable_readings.get_latest(patient_id)
    except Exception:
        return None


reading_probe: Callable[[str], Mapping[str, Any] | None] = _default_reading_probe


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def get_installation(principal: AcsPrincipal, installation_id: str) -> dict[str, Any]:
    """Confirma a primeira leitura do relógio instalado. Não devolve sinais vitais."""
    from sqlalchemy import text

    from src.ops.device_patient_overrides import normalize_device_id

    where, params = _territory_where(principal)
    with _engine().connect() as conn:
        row = conn.execute(
            text(
                "SELECT installation_id, patient_id, device_id, visit_id, installed_at FROM acs_device_installations "
                f"WHERE installation_id = :iid AND {where}"
            ),
            {**params, "iid": installation_id},
        ).fetchone()
    if row is None:
        raise AcsError(404, "ACS_INSTALLATION_NOT_FOUND")
    m = dict(row._mapping)
    installed_at = _parse_dt(m["installed_at"])
    device_key = normalize_device_id(_open(m["device_id"], "acs_installation.device_id"))
    latest = reading_probe(m["patient_id"]) or {}
    reading_at = _parse_dt(latest.get("measured_at") or latest.get("received_at") or latest.get("timestamp"))
    reading_device = normalize_device_id(str(latest.get("device_id") or ""))
    confirmed = bool(
        reading_at and installed_at and reading_at >= installed_at and (not reading_device or reading_device == device_key)
    )
    return {
        "installation_id": m["installation_id"],
        "patient_id": m["patient_id"],
        "visit_id": m.get("visit_id"),
        "installed_at": installed_at.isoformat() if installed_at else None,
        "first_reading": {
            "status": "CONFIRMED" if confirmed else "AWAITING_FIRST_READING",
            "first_reading_at": reading_at.isoformat() if confirmed and reading_at else None,
        },
    }
