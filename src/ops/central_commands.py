"""Ações de escrita da Central Operacional pela Web (BFF auditado): alertas, planos de cuidado e transições pós-alta.

Regras (fail-closed):
- o BFF autoriza o profissional no Identity, grava a auditoria (0010) e manda aqui o ``actor_ref`` (``web:<professional_id>``),
  o ``correlation_id`` e o TERRITÓRIO AUTORIZADO; o Core confere, dentro da mesma transação, que o registro
  (alerta, paciente do plano, episódio da transição) está nesse território. Fora dele → ``CentralNotFound`` (404, sem
  revelar que existe). Sem território → validação (422).
- cada comando grava UM evento principal em ``ops_record_events`` (só código) + uma linha em ``ops_record_details`` (014)
  com o ``correlation_id`` (UNIQUE: repetir o comando não grava duas vezes), o código do motivo e a nota CIFRADA (enc1:).
- concorrência otimista por ``version`` (``expected_version`` divergente → ``CentralConflict``, 409).
- nada de texto clínico em log; as mensagens de erro só trazem códigos.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from src.ops.central_store import (
    ALERT_STATUSES,
    TRANSITION_STATUSES,
    CentralConflict,
    CentralValidationError,
    POST_DISCHARGE_FIRST_CONTACT,
    _event,
    _event_id,
    _engine,
    _id,
    _iso,
    _table_exists,
    _ts,
    utcnow,
)
from src.ops.operational_patients import OperationalDbUnavailable, TerritoryScope

logger = logging.getLogger(__name__)

WEB_SOURCE = "WEB"
NOTE_MAX = 1000

ALERT_COMMANDS = ("ACKNOWLEDGE", "ADD_NOTE", "REFER", "RESOLVE", "REOPEN", "DISMISS", "OVERRIDE")
ALERT_OVERRIDE_COMMANDS = ("DISMISS", "OVERRIDE", "RESOLVE")
ALERT_REFER_CODES = ("REFER_RT", "REFER_UBS", "REFER_ACS_VISIT", "REFER_EMERGENCY", "REFER_SPECIALIST")
ALERT_RESOLVE_CODES = ("RESOLVED_CONTACT", "RESOLVED_VISIT", "RESOLVED_REFERRED", "RESOLVED_FALSE_POSITIVE", "RESOLVED_OTHER")
OVERRIDE_REASONS = (
    "SENSOR_FALSE_ALARM",
    "MOTION_ARTIFACT",
    "ALREADY_EVALUATED_STABLE",
    "CONDUCT_ADJUSTED",
    "READING_ERROR",
    "OTHER",
)
OVERRIDE_NOTE_REQUIRED = frozenset({"OTHER"})
ACTOR_ROLES = ("NURSE", "PHYSICIAN", "OPERATIONS_RT")
OVERRIDE_NOTE_MAX = 280

TRANSITION_COMMANDS = ("FOLLOW_UP", "UPDATE_STATUS")
FOLLOW_UP_CODES = ("CONTACT_PHONE", "CONTACT_HOME_VISIT", "CONTACT_UBS", "NO_CONTACT", "CLINICAL_UPDATE")
CONTACT_CODES = ("CONTACT_PHONE", "CONTACT_HOME_VISIT", "CONTACT_UBS")
COUNTERREFERRAL_STATUSES = ("PENDING", "AVAILABLE_TO_UNIT")

PLAN_ORIGINS = ("PERSONALIZED", "ALERT_AFTER_ACS_VISIT", "HOSPITAL_DISCHARGE")
PLAN_STATUSES = ("DRAFT", "ACTIVE", "COMPLETED")
ITEM_STATUSES = ("PENDING", "IN_PROGRESS", "COMPLETED")
CARE_TYPES = ("VITALS", "GUIDANCE", "MEDICATION_ADHERENCE", "UBS_APPOINTMENT", "ACS_VISIT", "PHARMACY_REVIEW",
              "NUTRITION_REVIEW", "PERSONALIZED_GUIDANCE")
MEDICATION_STATUSES = ("ACTIVE", "SUSPENDED")
MAX_PLAN_ITEMS = 30
MAX_PLAN_MEDICATIONS = 30


class CentralNotFound(LookupError):
    """Registro inexistente OU fora do território autorizado (mesma resposta, para não revelar existência)."""


# --------------------------------------------------------------------------- validação comum


def _one(value: Any, allowed: Sequence[str], field: str, *, required: bool = True) -> Optional[str]:
    if value is None and not required:
        return None
    if value not in allowed:
        raise CentralValidationError(f"{field} inválido")
    return value


def _actor(value: Any) -> str:
    actor = _id(value, "actor_ref")
    if not actor.startswith("web:") or len(actor) <= 4:
        raise CentralValidationError("actor_ref inválido")
    return actor


def _note(value: Any, *, required: bool = False) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise CentralValidationError("note obrigatória")
        return None
    if not isinstance(value, str):
        raise CentralValidationError("note inválida")
    cleaned = value.strip()
    if len(cleaned) > NOTE_MAX or any(ord(c) < 32 and c not in "\n\t" for c in cleaned):
        raise CentralValidationError("note inválida")
    return cleaned


def _version(value: Any) -> Optional[int]:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise CentralValidationError("expected_version inválido")
    return value


def _scopes(territories: Any) -> List[TerritoryScope]:
    if not isinstance(territories, (list, tuple)) or not territories:
        raise CentralValidationError("território obrigatório")
    out: List[TerritoryScope] = []
    for t in territories:
        if isinstance(t, TerritoryScope):
            out.append(t)
            continue
        if not isinstance(t, dict):
            raise CentralValidationError("território inválido")
        try:
            out.append(TerritoryScope(_id(t.get("municipality_id"), "municipality_id"),
                                      _id(t.get("ubs_id"), "ubs_id", required=False),
                                      _id(t.get("microarea_id"), "microarea_id", required=False)))
        except CentralValidationError:
            raise
        except Exception as exc:  # InvalidTerritoryScope
            raise CentralValidationError("território inválido") from exc
    return out


def in_territory(scopes: Sequence[TerritoryScope], municipality_id: Any, ubs_id: Any, microarea_id: Any) -> bool:
    """Mesma semântica de ``_territory_where`` (UBS ausente = município inteiro; microárea só dentro da UBS)."""
    mun = (municipality_id or "").strip() if isinstance(municipality_id, str) else ""
    ubs = (ubs_id or "").strip() if isinstance(ubs_id, str) else ""
    micro = (microarea_id or "").strip() if isinstance(microarea_id, str) else ""
    if not mun:
        return False
    for s in scopes:
        if s.municipality_id != mun:
            continue
        if s.ubs_id is None:
            return True
        if s.ubs_id != ubs:
            continue
        if s.microarea_id is None or s.microarea_id == micro:
            return True
    return False


def _crypto():
    try:
        from app.security import field_crypto  # type: ignore
    except Exception:
        return None
    try:
        return field_crypto if field_crypto.is_enabled() else None
    except Exception:
        return None


def _note_aad(event_id: str) -> str:
    return f"ops_record_details.note:{event_id}"


def _seal_note(conn, note: Optional[str], event_id: str) -> Optional[str]:
    if note is None:
        return None
    crypto = _crypto()
    if crypto is not None:
        return crypto.seal_text(note, aad=_note_aad(event_id))
    if (conn.engine.dialect.name or "").lower() == "sqlite":  # só testes locais, sem chave de campo
        return note
    raise OperationalDbUnavailable("cifra de campo indisponível: nota não gravada")


def open_note(value: Any, event_id: str) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    if not value.startswith("enc1:"):
        return value
    crypto = _crypto()
    if crypto is None:
        return None
    try:
        return crypto.open_text(value, aad=_note_aad(event_id))
    except Exception:
        return None


def _require_details(conn) -> None:
    if not _table_exists(conn, "ops_record_details"):
        raise OperationalDbUnavailable("migração 014 ausente")


def _require_overrides(conn) -> None:
    if not _table_exists(conn, "ops_alert_overrides"):
        raise OperationalDbUnavailable("migração 017 ausente")


def _override_note(value: Any, *, required: bool) -> Optional[str]:
    note = _note(value, required=required)
    if note is not None and len(note) > OVERRIDE_NOTE_MAX:
        raise CentralValidationError("note inválida")
    return note


def _record_override(conn, *, alert_id: str, rule_id: str, municipality_id: str, ubs_id: str, microarea_id: str,
                     actor: str, actor_role: str, original_decision: str, original_status: str, human_decision: str,
                     override_reason: str, event_id: str, correlation_id: str, at) -> None:
    from sqlalchemy import text

    conn.execute(
        text(
            "INSERT INTO ops_alert_overrides (override_id, alert_id, rule_id, municipality_id, ubs_id, microarea_id, "
            "actor_ref, actor_role, decided_at, original_decision, original_status, human_decision, override_reason, "
            "event_id, correlation_id, created_at) VALUES (:id, :aid, :rule, :mun, :ubs, :micro, :actor, :role, :at, "
            ":orig, :ost, :human, :reason, :eid, :corr, :at)"
        ),
        {
            "id": f"ovr_{uuid.uuid4().hex[:20]}", "aid": alert_id, "rule": rule_id, "mun": municipality_id,
            "ubs": ubs_id, "micro": microarea_id, "actor": actor, "role": actor_role, "at": _iso(at),
            "orig": original_decision, "ost": original_status, "human": human_decision, "reason": override_reason,
            "eid": event_id, "corr": correlation_id,
        },
    )


def _replayed(conn, correlation_id: str, entity_type: str) -> Optional[Dict[str, Any]]:
    from sqlalchemy import text

    row = conn.execute(text("SELECT event_id, entity_type, entity_id, command FROM ops_record_details WHERE correlation_id=:c"),
                       {"c": correlation_id}).mappings().fetchone()
    if not row:
        return None
    if row["entity_type"] != entity_type:
        raise CentralConflict("correlation_id já usado em outro registro")
    return dict(row)


def _primary(conn, *, entity_type: str, entity_id: str, action: str, command: str, actor: str, correlation_id: str,
             reason_code: Optional[str], note: Optional[str], at) -> str:
    """Evento principal do comando (código) + detalhe (correlação, motivo, nota cifrada) na mesma transação."""
    from sqlalchemy import text

    event_id = _event_id()
    conn.execute(
        text("INSERT INTO ops_record_events (event_id, entity_type, entity_id, action, actor_ref, source, seed_tag, occurred_at) "
             "VALUES (:id, :et, :eid, :action, :actor, :source, NULL, :at)"),
        {"id": event_id, "et": entity_type, "eid": entity_id, "action": action, "actor": actor, "source": WEB_SOURCE, "at": _iso(at)},
    )
    conn.execute(
        text("INSERT INTO ops_record_details (event_id, entity_type, entity_id, correlation_id, command, reason_code, note_enc, "
             "actor_ref, created_at) VALUES (:id, :et, :eid, :corr, :cmd, :reason, :note, :actor, :at)"),
        {"id": event_id, "et": entity_type, "eid": entity_id, "corr": correlation_id, "cmd": command, "reason": reason_code,
         "note": _seal_note(conn, note, event_id), "actor": actor, "at": _iso(at)},
    )
    return event_id


def _run(fn):
    """Traduz falhas de banco em indisponibilidade (sem SQL/URL na mensagem); preserva erros de domínio."""
    try:
        return fn()
    except (CentralValidationError, CentralConflict, CentralNotFound, OperationalDbUnavailable):
        raise
    except Exception as exc:
        name = type(exc).__name__
        if name == "IntegrityError":
            raise CentralConflict("comando concorrente ou repetido") from exc
        logger.warning("Falha na escrita da Central: %s", name)
        raise OperationalDbUnavailable(name) from exc


# --------------------------------------------------------------------------- alertas


def alert_command(alert_id: str, body: Dict[str, Any], *, engine=None) -> Dict[str, Any]:
    """ACKNOWLEDGE (assumir), ADD_NOTE (nota), REFER (encaminhar), RESOLVE (encerrar),
    DISMISS (descartar), OVERRIDE (sobrescrever a decisão automática) e REOPEN (reabrir).

    DISMISS, OVERRIDE e RESOLVE exigem ``override_reason`` estruturado e ``actor_role``.
    Sem isso o comando é recusado (422) e nada é gravado.
    """
    from sqlalchemy import text

    aid = _id(alert_id, "alert_id")
    command = _one(body.get("command"), ALERT_COMMANDS, "command")
    actor = _actor(body.get("actor_ref"))
    correlation = _id(body.get("correlation_id"), "correlation_id")
    scopes = _scopes(body.get("territories"))
    expected = _version(body.get("expected_version"))
    reason: Optional[str] = None
    override_reason: Optional[str] = None
    actor_role: Optional[str] = None
    if command == "REFER":
        reason = _one(body.get("reason_code"), ALERT_REFER_CODES, "reason_code")
    elif command == "RESOLVE":
        reason = _one(body.get("reason_code"), ALERT_RESOLVE_CODES, "reason_code")
    elif body.get("reason_code") is not None:
        raise CentralValidationError("reason_code não se aplica")
    if command in ALERT_OVERRIDE_COMMANDS:
        override_reason = _one(body.get("override_reason"), OVERRIDE_REASONS, "override_reason")
        actor_role = _one(body.get("actor_role"), ACTOR_ROLES, "actor_role")
        note = _override_note(body.get("note"), required=override_reason in OVERRIDE_NOTE_REQUIRED)
    else:
        if body.get("override_reason") is not None:
            raise CentralValidationError("override_reason não se aplica")
        if body.get("actor_role") is not None:
            raise CentralValidationError("actor_role não se aplica")
        note = _note(body.get("note"), required=command == "ADD_NOTE")
    engine = engine or _engine()

    def tx():
        with engine.begin() as conn:
            _require_details(conn)
            if command in ALERT_OVERRIDE_COMMANDS:
                _require_overrides(conn)
            previous = _replayed(conn, correlation, "ALERT")
            if previous:
                if previous["entity_id"] != aid:
                    raise CentralConflict("correlation_id já usado em outro registro")
                row = conn.execute(text("SELECT status, version FROM ops_alerts WHERE alert_id=:id"), {"id": aid}).mappings().fetchone()
                return {"alert_id": aid, "status": row["status"], "version": int(row["version"]), "event_id": previous["event_id"],
                        "replayed": True}
            row = conn.execute(text("SELECT alert_id, patient_id, municipality_id, ubs_id, microarea_id, status, responsible_role, "
                                    "alert_type, source, version FROM ops_alerts WHERE alert_id=:id"), {"id": aid}).mappings().fetchone()
            if not row or not in_territory(scopes, row["municipality_id"], row["ubs_id"], row["microarea_id"]):
                raise CentralNotFound("alerta não encontrado")
            current = int(row["version"] or 1)
            if expected is not None and expected != current:
                raise CentralConflict("versão do alerta mudou")
            status, role, closed = row["status"], row["responsible_role"], None
            original_status = row["status"]
            set_closed = False
            if command == "ACKNOWLEDGE":
                if status == "CLOSED":
                    raise CentralConflict("alerta encerrado: reabra antes de assumir")
                action, status = "ALERT_ACKNOWLEDGED", "IN_REVIEW"
            elif command == "ADD_NOTE":
                action = "ALERT_NOTE_ADDED"
            elif command == "REFER":
                if status == "CLOSED":
                    raise CentralConflict("alerta encerrado: reabra antes de encaminhar")
                action = "ALERT_REFERRED"
                if reason == "REFER_RT":
                    status, role = "AWAITING_RT", "OPERATIONS_RT"
                elif status == "NEW":
                    status = "IN_REVIEW"
            elif command == "RESOLVE":
                if status == "CLOSED":
                    raise CentralConflict("alerta já encerrado")
                action, status, closed, set_closed = "ALERT_CLOSED", "CLOSED", utcnow(), True
            elif command == "DISMISS":
                if status == "CLOSED":
                    raise CentralConflict("alerta já encerrado")
                action, status, closed, set_closed = "ALERT_DISMISSED", "CLOSED", utcnow(), True
            elif command == "OVERRIDE":
                if status == "CLOSED":
                    raise CentralConflict("alerta já encerrado")
                action, status, closed, set_closed = "ALERT_OVERRIDDEN", "CLOSED", utcnow(), True
            else:  # REOPEN
                if status != "CLOSED":
                    raise CentralConflict("só alerta encerrado pode ser reaberto")
                if row["source"] == "ALERT_MATRIX":
                    dup = conn.execute(text("SELECT 1 FROM ops_alerts WHERE patient_id=:p AND alert_type=:t AND source='ALERT_MATRIX' "
                                            "AND status <> 'CLOSED' AND alert_id <> :id"),
                                       {"p": row["patient_id"], "t": row["alert_type"], "id": aid}).fetchone()
                    if dup:
                        raise CentralConflict("já existe alerta aberto da mesma regra para o paciente")
                action, status, set_closed = "ALERT_REOPENED", "IN_REVIEW", True
            now = utcnow()
            updated = conn.execute(
                text("UPDATE ops_alerts SET status=:status, responsible_role=:role, "
                     + ("closed_at=:closed, " if set_closed else "")
                     + "version=version+1, updated_at=:now WHERE alert_id=:id AND version=:v"),
                {"status": status, "role": role, "closed": _iso(closed), "now": _iso(now), "id": aid, "v": current},
            )
            if updated.rowcount != 1:
                raise CentralConflict("versão do alerta mudou")
            detail_reason = override_reason if command in ("DISMISS", "OVERRIDE") else reason
            event_id = _primary(conn, entity_type="ALERT", entity_id=aid, action=action, command=command, actor=actor,
                                correlation_id=correlation, reason_code=detail_reason, note=note, at=now)
            if command in ALERT_OVERRIDE_COMMANDS:
                original = f"{row['source']}:{row['alert_type']}:{original_status}"
                _record_override(
                    conn, alert_id=aid, rule_id=row["alert_type"], municipality_id=row["municipality_id"],
                    ubs_id=row["ubs_id"], microarea_id=row["microarea_id"], actor=actor, actor_role=actor_role or "",
                    original_decision=original, original_status=original_status, human_decision=command,
                    override_reason=override_reason or "", event_id=event_id, correlation_id=correlation, at=now,
                )
            result = {"alert_id": aid, "status": status, "version": current + 1, "event_id": event_id, "replayed": False}
            if override_reason:
                result["override_reason"] = override_reason
                result["human_decision"] = command
            return result

    return _run(tx)


# --------------------------------------------------------------------------- transições pós-alta


def transition_command(hospitalization_id: str, body: Dict[str, Any], *, engine=None) -> Dict[str, Any]:
    """FOLLOW_UP (evolução/acompanhamento) e UPDATE_STATUS (status, contrarreferência e plano da transição)."""
    from sqlalchemy import text

    hid = _id(hospitalization_id, "hospitalization_id")
    command = _one(body.get("command"), TRANSITION_COMMANDS, "command")
    actor = _actor(body.get("actor_ref"))
    correlation = _id(body.get("correlation_id"), "correlation_id")
    scopes = _scopes(body.get("territories"))
    expected = _version(body.get("expected_version"))
    reason: Optional[str] = None
    new_status = counter = plan_id = None
    contact_at = None
    if command == "FOLLOW_UP":
        reason = _one(body.get("reason_code"), FOLLOW_UP_CODES, "reason_code")
        note = _note(body.get("note"), required=True)
        contact_at = _ts(body.get("contact_at"), "contact_at", required=False)
    else:
        new_status = _one(body.get("status"), TRANSITION_STATUSES, "status", required=False)
        counter = _one(body.get("counterreferral_status"), COUNTERREFERRAL_STATUSES, "counterreferral_status", required=False)
        plan_id = _id(body.get("care_plan_id"), "care_plan_id", required=False)
        if new_status is None and counter is None and plan_id is None:
            raise CentralValidationError("nada para atualizar")
        note = _note(body.get("note"))
    engine = engine or _engine()

    def tx():
        with engine.begin() as conn:
            _require_details(conn)
            previous = _replayed(conn, correlation, "CARE_TRANSITION")
            if previous:
                if previous["entity_id"] != f"{hid}:transicao":
                    raise CentralConflict("correlation_id já usado em outro registro")
                row = conn.execute(text("SELECT status, version FROM ops_care_transitions WHERE hospitalization_id=:h"), {"h": hid}).mappings().fetchone()
                return {"hospitalization_id": hid, "transition_id": previous["entity_id"], "status": row["status"],
                        "version": int(row["version"]), "event_id": previous["event_id"], "replayed": True}
            if not _table_exists(conn, "acs_hospitalizations"):
                raise CentralNotFound("episódio não encontrado")
            h = conn.execute(text("SELECT patient_id, municipality_id, ubs_id, microarea_id, status, discharged_at FROM acs_hospitalizations "
                                  "WHERE hospitalization_id=:id"), {"id": hid}).mappings().fetchone()
            if not h or not in_territory(scopes, h["municipality_id"], h["ubs_id"], h["microarea_id"]):
                raise CentralNotFound("episódio não encontrado")
            if h["status"] != "DISCHARGED" or h["discharged_at"] is None:
                raise CentralConflict("transição só existe após a alta")
            discharged = _ts(h["discharged_at"], "discharged_at")
            now = utcnow()
            if plan_id is not None:
                _plan_of_patient(conn, plan_id, h["patient_id"])
            cur = conn.execute(text("SELECT transition_id, status, first_contact_at, counterreferral_status, care_plan_id, version "
                                    "FROM ops_care_transitions WHERE hospitalization_id=:h"), {"h": hid}).mappings().fetchone()
            tid = f"{hid}:transicao"
            if cur is None:
                if expected is not None and expected != 1:
                    raise CentralConflict("versão da transição mudou")
                initial = "WAITING_CARE_PLAN"
                conn.execute(text(
                    "INSERT INTO ops_care_transitions (transition_id, hospitalization_id, status, destination_health_unit_id, "
                    "first_contact_deadline_at, counterreferral_status, source, source_ref, seed_tag, version, created_by, created_at, updated_at) "
                    "VALUES (:tid, :hid, :st, :dest, :fdl, 'PENDING', :src, NULL, NULL, 1, :actor, :now, :now)"),
                    {"tid": tid, "hid": hid, "st": initial, "dest": h["ubs_id"], "fdl": _iso(discharged + POST_DISCHARGE_FIRST_CONTACT),
                     "src": WEB_SOURCE, "actor": actor, "now": _iso(now)})
                _event(conn, "CARE_TRANSITION", tid, "TRANSITION_OPENED", actor, WEB_SOURCE, None, now)
                cur = {"transition_id": tid, "status": initial, "first_contact_at": None, "counterreferral_status": "PENDING",
                       "care_plan_id": None, "version": 1}
            current = int(cur["version"] or 1)
            if expected is not None and expected != current:
                raise CentralConflict("versão da transição mudou")
            status = cur["status"]
            sets: Dict[str, Any] = {}
            extra_events: List[str] = []
            if command == "FOLLOW_UP":
                if status == "COMPLETED":
                    raise CentralConflict("transição concluída")
                action = "TRANSITION_FOLLOW_UP_RECORDED"
                if reason in CONTACT_CODES and not cur["first_contact_at"]:
                    when = contact_at or now
                    if when < discharged or when > now:
                        raise CentralValidationError("contact_at fora do intervalo")
                    sets["first_contact_at"] = _iso(when)
                    extra_events.append("FIRST_CONTACT_RECORDED")
            else:
                action = "TRANSITION_UPDATED"
                if new_status is not None and new_status != status:
                    if status == "COMPLETED":
                        raise CentralConflict("transição concluída")
                    sets["status"] = new_status
                    if new_status == "COMPLETED":
                        sets["completed_at"] = _iso(now)
                        extra_events.append("TRANSITION_COMPLETED")
                    else:
                        extra_events.append("TRANSITION_STATUS_CHANGED")
                if counter is not None and counter != cur["counterreferral_status"]:
                    sets["counterreferral_status"] = counter
                    if counter == "AVAILABLE_TO_UNIT":
                        extra_events.append("COUNTERREFERRAL_AVAILABLE")
                if plan_id is not None and plan_id != cur["care_plan_id"]:
                    sets["care_plan_id"] = plan_id
                    extra_events.append("TRANSITION_PLAN_LINKED")
                if not sets and note is None:
                    raise CentralConflict("nada mudou")
            assigns = "".join(f"{k}=:{k}, " for k in sets)
            updated = conn.execute(
                text(f"UPDATE ops_care_transitions SET {assigns}version=version+1, updated_at=:now WHERE hospitalization_id=:h AND version=:v"),
                {**sets, "now": _iso(now), "h": hid, "v": current},
            )
            if updated.rowcount != 1:
                raise CentralConflict("versão da transição mudou")
            event_id = _primary(conn, entity_type="CARE_TRANSITION", entity_id=tid, action=action, command=command, actor=actor,
                                correlation_id=correlation, reason_code=reason, note=note, at=now)
            for extra in extra_events:
                _event(conn, "CARE_TRANSITION", tid, extra, actor, WEB_SOURCE, None, now)
            return {"hospitalization_id": hid, "transition_id": tid, "status": sets.get("status", status), "version": current + 1,
                    "event_id": event_id, "replayed": False}

    return _run(tx)


# --------------------------------------------------------------------------- planos de cuidado (wa_care_plans, 008)


def _care():
    try:
        from app.services import whatsapp_care as care  # type: ignore
    except ImportError as exc:  # sem pacote secure não há modelo de plano
        raise OperationalDbUnavailable("modelo de plano indisponível") from exc
    return care


def _enrollment(conn, patient_id: str) -> Optional[Dict[str, Any]]:
    from sqlalchemy import text

    if not _table_exists(conn, "enrollments"):
        return None
    row = conn.execute(text("SELECT patient_id, municipality_id, ubs_id, microarea_id FROM enrollments WHERE patient_id=:p"),
                       {"p": patient_id}).mappings().fetchone()
    return dict(row) if row else None


def _plan_patient(conn, care, plan: Dict[str, Any]) -> Optional[str]:
    try:
        pid = care._pid(plan)
    except Exception:
        return None
    if not pid or care.patient_ref(pid) != plan["patient_ref"]:
        return None  # pseudônimo divergente: não confia
    return pid


def _plan_of_patient(conn, plan_id: str, patient_id: str) -> None:
    from sqlalchemy import text

    care = _care()
    plan = conn.execute(text("SELECT care_plan_id, patient_ref, patient_id_enc FROM wa_care_plans WHERE care_plan_id=:id"),
                        {"id": plan_id}).mappings().fetchone()
    if not plan or care.patient_ref(patient_id) != plan["patient_ref"]:
        raise CentralValidationError("care_plan_id não é deste paciente")


def _clean_items(raw: Any) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_PLAN_ITEMS:
        raise CentralValidationError("items inválido")
    out = []
    for it in raw:
        if not isinstance(it, dict):
            raise CentralValidationError("item inválido")
        out.append({
            "care_plan_item_id": _id(it.get("care_plan_item_id"), "care_plan_item_id", required=False),
            "care_type": _one(it.get("care_type"), CARE_TYPES, "care_type"),
            "status": _one(it.get("status", "PENDING"), ITEM_STATUSES, "item status"),
        })
    return out


def _clean_medications(raw: Any) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_PLAN_MEDICATIONS:
        raise CentralValidationError("medications inválido")
    out = []
    for m in raw:
        if not isinstance(m, dict):
            raise CentralValidationError("medicação inválida")
        as_needed = m.get("as_needed", False)
        if not isinstance(as_needed, bool):
            raise CentralValidationError("as_needed inválido")
        out.append({
            "medication_entry_id": _id(m.get("medication_entry_id"), "medication_entry_id", required=False),
            "official_orientation_ref": _id(m.get("official_orientation_ref"), "official_orientation_ref"),
            "status": _one(m.get("status", "ACTIVE"), MEDICATION_STATUSES, "medication status"),
            "as_needed": as_needed,
        })
    return out


def _write_items(conn, care, plan_id: str, items: List[Dict[str, Any]], now_iso: str) -> int:
    from sqlalchemy import text

    changed = 0
    for it in items:
        item_id = it["care_plan_item_id"] or f"{plan_id}:i{uuid.uuid4().hex[:10]}"
        existing = conn.execute(text("SELECT care_plan_id, status, care_type FROM wa_care_plan_items WHERE care_plan_item_id=:id"),
                                {"id": item_id}).mappings().fetchone()
        if existing is not None and existing["care_plan_id"] != plan_id:
            raise CentralConflict("item pertence a outro plano")
        if existing is None:
            if it["care_plan_item_id"]:
                raise CentralNotFound("item não encontrado")
            conn.execute(text("INSERT INTO wa_care_plan_items (care_plan_item_id, care_plan_id, care_type, catalog_ref, status, "
                              "patient_content_enc, content_version, updated_at) VALUES (:id, :plan, :type, NULL, :st, NULL, 1, :now)"),
                         {"id": item_id, "plan": plan_id, "type": it["care_type"], "st": it["status"], "now": now_iso})
            changed += 1
        elif existing["status"] != it["status"] or existing["care_type"] != it["care_type"]:
            conn.execute(text("UPDATE wa_care_plan_items SET care_type=:type, status=:st, updated_at=:now WHERE care_plan_item_id=:id"),
                         {"id": item_id, "type": it["care_type"], "st": it["status"], "now": now_iso})
            if it["status"] == "COMPLETED":
                care._cancel_open_dispatches(conn, "schedule_id IN (SELECT schedule_id FROM wa_care_schedules WHERE target_kind='CARE_ITEM' "
                                                   "AND target_id=:id)", {"id": item_id}, "item_completed")
            changed += 1
    return changed


def _write_medications(conn, care, plan_id: str, meds: List[Dict[str, Any]], actor: str, now_iso: str) -> int:
    from sqlalchemy import text

    changed = 0
    for m in meds:
        entry_id = m["medication_entry_id"] or f"{plan_id}:m{uuid.uuid4().hex[:10]}"
        existing = conn.execute(text("SELECT care_plan_id, status, as_needed, official_orientation_ref FROM wa_care_medications "
                                     "WHERE medication_entry_id=:id"), {"id": entry_id}).mappings().fetchone()
        if existing is not None and existing["care_plan_id"] != plan_id:
            raise CentralConflict("medicação pertence a outro plano")
        if existing is None:
            if m["medication_entry_id"]:
                raise CentralNotFound("medicação não encontrada")
            conn.execute(text("INSERT INTO wa_care_medications (medication_entry_id, care_plan_id, official_orientation_ref, instruction_enc, "
                              "instruction_version, as_needed, source, reconciled_by, reconciled_at, valid_from, valid_until, status, updated_at) "
                              "VALUES (:id, :plan, :ref, NULL, 1, :prn, 'WEB_PROFESSIONAL', :actor, :now, :now, NULL, :st, :now)"),
                         {"id": entry_id, "plan": plan_id, "ref": m["official_orientation_ref"], "prn": m["as_needed"], "actor": actor,
                          "st": m["status"], "now": now_iso})
            changed += 1
            continue
        if (existing["status"], bool(existing["as_needed"]), existing["official_orientation_ref"]) == (m["status"], m["as_needed"], m["official_orientation_ref"]):
            continue
        conn.execute(text("UPDATE wa_care_medications SET official_orientation_ref=:ref, as_needed=:prn, status=:st, reconciled_by=:actor, "
                          "reconciled_at=:now, updated_at=:now WHERE medication_entry_id=:id"),
                     {"id": entry_id, "ref": m["official_orientation_ref"], "prn": m["as_needed"], "st": m["status"], "actor": actor, "now": now_iso})
        where = "target_kind='MEDICATION' AND target_id=:id"
        # Suspender mensagens não é orientar suspender o remédio; mudança de orientação pede revisão das agendas.
        care._schedules_to(conn, where, {"id": entry_id}, "CANCELLED" if m["status"] == "SUSPENDED" else "NEEDS_REVIEW")
        changed += 1
    return changed


def create_care_plan(body: Dict[str, Any], *, engine=None) -> Dict[str, Any]:
    """Cria plano de cuidado (wa_care_plans) para paciente do território, com itens de acompanhamento, medicações e metas (nota)."""
    from sqlalchemy import text

    care = _care()
    actor = _actor(body.get("actor_ref"))
    correlation = _id(body.get("correlation_id"), "correlation_id")
    scopes = _scopes(body.get("territories"))
    patient_id = _id(body.get("patient_id"), "patient_id")
    origin = _one(body.get("origin", "PERSONALIZED"), PLAN_ORIGINS, "origin")
    status = _one(body.get("status", "DRAFT"), PLAN_STATUSES[:2], "status")
    hosp = _id(body.get("hospitalization_id"), "hospitalization_id", required=False)
    responsible = _id(body.get("responsible_professional_id") or actor[4:], "responsible_professional_id")
    items = _clean_items(body.get("items"))
    meds = _clean_medications(body.get("medications"))
    goals = _note(body.get("goals"))
    if any(i["care_plan_item_id"] for i in items) or any(m["medication_entry_id"] for m in meds):
        raise CentralValidationError("plano novo não aceita ids de item/medicação")
    if origin == "HOSPITAL_DISCHARGE" and not hosp:
        raise CentralValidationError("plano de alta exige hospitalization_id")
    engine = engine or _engine()

    def tx():
        with engine.begin() as conn:
            _require_details(conn)
            if not _table_exists(conn, "wa_care_plans"):
                raise OperationalDbUnavailable("migração 008 ausente")
            previous = _replayed(conn, correlation, "CARE_PLAN")
            if previous:
                row = conn.execute(text("SELECT status, plan_version FROM wa_care_plans WHERE care_plan_id=:id"),
                                   {"id": previous["entity_id"]}).mappings().fetchone()
                return {"care_plan_id": previous["entity_id"], "status": row["status"], "version": int(row["plan_version"]),
                        "event_id": previous["event_id"], "replayed": True}
            e = _enrollment(conn, patient_id)
            if not e or not in_territory(scopes, e["municipality_id"], e["ubs_id"], e["microarea_id"]):
                raise CentralNotFound("paciente não encontrado")
            trans = None
            if hosp:
                h = conn.execute(text("SELECT patient_id, status FROM acs_hospitalizations WHERE hospitalization_id=:id"), {"id": hosp}).mappings().fetchone() \
                    if _table_exists(conn, "acs_hospitalizations") else None
                if not h or h["patient_id"] != patient_id:
                    raise CentralValidationError("hospitalization_id não é deste paciente")
                trans = f"{hosp}:transicao"
            plan_id = f"cp_{uuid.uuid4().hex[:20]}"
            now = utcnow()
            now_iso = _iso(now)
            conn.execute(text(
                "INSERT INTO wa_care_plans (care_plan_id, patient_ref, patient_id_enc, origin, status, hospitalization_id, transition_id, "
                "plan_version, responsible_professional_id, timezone, created_by, created_at, updated_at) VALUES (:id, :pref, :penc, :origin, "
                ":st, :hosp, :trans, 1, :resp, 'America/Sao_Paulo', :actor, :now, :now)"),
                {"id": plan_id, "pref": care.patient_ref(patient_id), "penc": care._penc(patient_id), "origin": origin, "st": status,
                 "hosp": hosp, "trans": trans, "resp": responsible, "actor": actor, "now": now_iso})
            event_id = _primary(conn, entity_type="CARE_PLAN", entity_id=plan_id, action="PLAN_RECORDED", command="CREATE", actor=actor,
                                correlation_id=correlation, reason_code="GOALS" if goals else None, note=goals, at=now)
            if _write_items(conn, care, plan_id, items, now_iso):
                _event(conn, "CARE_PLAN", plan_id, "PLAN_ITEMS_UPDATED", actor, WEB_SOURCE, None, now)
            if _write_medications(conn, care, plan_id, meds, actor, now_iso):
                _event(conn, "CARE_PLAN", plan_id, "PLAN_MEDICATIONS_UPDATED", actor, WEB_SOURCE, None, now)
            if status == "ACTIVE":
                _event(conn, "CARE_PLAN", plan_id, "PLAN_ACTIVATED", actor, WEB_SOURCE, None, now)
            if trans and _table_exists(conn, "ops_care_transitions"):
                # Liga o plano à transição já gravada que ainda não tem plano (sem criar transição nem mudar status).
                linked = conn.execute(text("UPDATE ops_care_transitions SET care_plan_id=:p, version=version+1, updated_at=:now "
                                           "WHERE hospitalization_id=:h AND care_plan_id IS NULL"), {"p": plan_id, "now": now_iso, "h": hosp})
                if linked.rowcount == 1:
                    _event(conn, "CARE_TRANSITION", trans, "TRANSITION_PLAN_LINKED", actor, WEB_SOURCE, None, now)
            return {"care_plan_id": plan_id, "status": status, "version": 1, "event_id": event_id, "replayed": False}

    return _run(tx)


def update_care_plan(care_plan_id: str, body: Dict[str, Any], *, engine=None) -> Dict[str, Any]:
    """Edita status, itens de acompanhamento, medicações e metas (nota) de um plano do território."""
    from sqlalchemy import text

    care = _care()
    plan_id = _id(care_plan_id, "care_plan_id")
    actor = _actor(body.get("actor_ref"))
    correlation = _id(body.get("correlation_id"), "correlation_id")
    scopes = _scopes(body.get("territories"))
    expected = _version(body.get("expected_version"))
    if expected is None:
        raise CentralValidationError("expected_version obrigatório")
    status = _one(body.get("status"), PLAN_STATUSES, "status", required=False)
    items = _clean_items(body.get("items"))
    meds = _clean_medications(body.get("medications"))
    goals = _note(body.get("goals"))
    note = _note(body.get("note"))
    if goals is not None and note is not None:
        raise CentralValidationError("envie metas ou nota, não as duas")
    if status is None and not items and not meds and goals is None and note is None:
        raise CentralValidationError("nada para atualizar")
    engine = engine or _engine()

    def tx():
        with engine.begin() as conn:
            _require_details(conn)
            previous = _replayed(conn, correlation, "CARE_PLAN")
            if previous:
                if previous["entity_id"] != plan_id:
                    raise CentralConflict("correlation_id já usado em outro registro")
                row = conn.execute(text("SELECT status, plan_version FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id}).mappings().fetchone()
                return {"care_plan_id": plan_id, "status": row["status"], "version": int(row["plan_version"]),
                        "event_id": previous["event_id"], "replayed": True}
            plan = conn.execute(text("SELECT care_plan_id, patient_ref, patient_id_enc, status, plan_version FROM wa_care_plans "
                                     "WHERE care_plan_id=:id"), {"id": plan_id}).mappings().fetchone()
            pid = _plan_patient(conn, care, dict(plan)) if plan else None
            e = _enrollment(conn, pid) if pid else None
            if not e or not in_territory(scopes, e["municipality_id"], e["ubs_id"], e["microarea_id"]):
                raise CentralNotFound("plano não encontrado")
            current = int(plan["plan_version"] or 1)
            if expected != current:
                raise CentralConflict("versão do plano mudou")
            old_status = plan["status"]
            now = utcnow()
            now_iso = _iso(now)
            new_status = status or old_status
            updated = conn.execute(text("UPDATE wa_care_plans SET status=:st, plan_version=plan_version+1, updated_at=:now "
                                        "WHERE care_plan_id=:id AND plan_version=:v"), {"st": new_status, "now": now_iso, "id": plan_id, "v": current})
            if updated.rowcount != 1:
                raise CentralConflict("versão do plano mudou")
            if new_status != "ACTIVE" and new_status != old_status:
                care._cancel_open_dispatches(conn, "schedule_id IN (SELECT schedule_id FROM wa_care_schedules WHERE care_plan_id=:id)",
                                             {"id": plan_id}, f"plan_{new_status.lower()}")
            if goals is not None:
                action, reason, text_value = "PLAN_GOALS_UPDATED", "GOALS", goals
            elif note is not None:
                action, reason, text_value = "PLAN_NOTE_ADDED", None, note
            else:
                action, reason, text_value = "PLAN_UPDATED", None, None
            event_id = _primary(conn, entity_type="CARE_PLAN", entity_id=plan_id, action=action, command="UPDATE", actor=actor,
                                correlation_id=correlation, reason_code=reason, note=text_value, at=now)
            if _write_items(conn, care, plan_id, items, now_iso):
                _event(conn, "CARE_PLAN", plan_id, "PLAN_ITEMS_UPDATED", actor, WEB_SOURCE, None, now)
            if _write_medications(conn, care, plan_id, meds, actor, now_iso):
                _event(conn, "CARE_PLAN", plan_id, "PLAN_MEDICATIONS_UPDATED", actor, WEB_SOURCE, None, now)
            if new_status != old_status:
                _event(conn, "CARE_PLAN", plan_id, {"ACTIVE": "PLAN_ACTIVATED", "COMPLETED": "PLAN_COMPLETED"}.get(new_status, "PLAN_RETURNED_TO_DRAFT"),
                       actor, WEB_SOURCE, None, now)
            return {"care_plan_id": plan_id, "status": new_status, "version": current + 1, "event_id": event_id, "replayed": False}

    return _run(tx)


# --------------------------------------------------------------------------- consultas/visitas (015)
# A Central Operacional é a fonte oficial das consultas (UBS_APPOINTMENT) e visitas (ACS_VISIT) do plano: a equipe
# confirma, remarca ou cancela; o Core grava o evento oficial no item (008 + 015), ajusta a agenda de lembretes do
# WhatsApp e nunca deixa sair lembrete de consulta antiga, cancelada ou já ocorrida.

APPOINTMENT_COMMANDS = ("CONFIRM", "RESCHEDULE", "CANCEL")
APPOINTMENT_TYPES = ("UBS_APPOINTMENT", "ACS_VISIT")
# Texto padrão ao paciente (decisão Next2U 11/12/2026), aprovado por quem confirma.
APPOINTMENT_DEFAULT_CONTENT = {"UBS_APPOINTMENT": "Consulta na UBS", "ACS_VISIT": "Visita domiciliar da UBS"}
APPOINTMENT_ACTIONS = {"CONFIRM": "APPOINTMENT_CONFIRMED", "RESCHEDULE": "APPOINTMENT_RESCHEDULED", "CANCEL": "APPOINTMENT_CANCELLED"}
APPOINTMENT_STATES = {"CONFIRM": "CONFIRMED", "RESCHEDULE": "RESCHEDULED", "CANCEL": "CANCELLED"}
APPOINTMENT_TZ = "America/Sao_Paulo"
LOCATION_MAX = 120
MAX_REMINDER_TIMES = 3
MAX_APPOINTMENT_DAYS_AHEAD = 366


def _appointment_at(value: Any) -> Any:
    """Data/hora da consulta: ISO 8601 COM fuso (a Web manda -03:00); guardada em UTC."""
    if not isinstance(value, str) or len(value) > 40 or "T" not in value:
        raise CentralValidationError("scheduled_at inválido")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise CentralValidationError("scheduled_at inválido") from exc
    if parsed.tzinfo is None:
        raise CentralValidationError("scheduled_at precisa de fuso (ex.: -03:00)")
    now = utcnow()
    if parsed <= now:
        raise CentralValidationError("scheduled_at no passado")
    if parsed > now + timedelta(days=MAX_APPOINTMENT_DAYS_AHEAD):
        raise CentralValidationError("scheduled_at distante demais")
    return parsed


def _reminder_times(care, value: Any) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_REMINDER_TIMES:
        raise CentralValidationError("reminder_times inválido")
    try:
        times = sorted({care.parse_hhmm(v if isinstance(v, str) else "") for v in value})
    except care.CareValidationError as exc:
        raise CentralValidationError("reminder_times inválido") from exc
    return [t.strftime("%H:%M") for t in times]


def _location(care, value: Any, required: bool) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise CentralValidationError("location obrigatório")
        return None
    if not isinstance(value, str):
        raise CentralValidationError("location inválido")
    try:
        return care._guard_patient_text(value, "location", LOCATION_MAX)
    except care.CareValidationError as exc:
        raise CentralValidationError("location inválido") from exc


def _protocol(care, value: Any) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise CentralValidationError("protocol inválido")
    try:
        return care.validate_official_id(value.strip(), "protocol")
    except care.CareValidationError as exc:
        raise CentralValidationError("protocol inválido") from exc


def _when_text(care, at, location: Optional[str]) -> str:
    local = at.astimezone(care.tz_offset(APPOINTMENT_TZ))
    text_value = f"{local:%d/%m/%Y} às {local:%H:%M}"
    return f"{text_value}, {location}" if location else text_value


def _reminder_blocks(conn, care, plan: Dict[str, Any], item_id: str, at) -> List[str]:
    """Por que o lembrete ainda não sai (códigos; a consulta fica registrada mesmo assim)."""
    from sqlalchemy import text

    reasons: List[str] = []
    if plan["status"] != "ACTIVE":
        reasons.append("PLAN_NOT_ACTIVE")
    if not care._active_selection(conn, plan["patient_ref"]):
        reasons.append("PATIENT_NOT_SELECTED")
    if not care._consents_for(conn, plan["patient_ref"], "CARE_PLAN"):
        reasons.append("NO_WHATSAPP_CONSENT")
    sched = conn.execute(
        text("SELECT schedule_id FROM wa_care_schedules WHERE target_kind='CARE_ITEM' AND target_id=:id AND status='ACTIVE'"),
        {"id": item_id},
    ).fetchone()
    if sched is None:
        reasons.append("NO_REMINDER_SCHEDULE")
    return reasons


def _create_appointment_schedule(conn, care, plan: Dict[str, Any], item_id: str, times: List[str], at, actor: str,
                                 now) -> Optional[str]:
    """Agenda de lembretes do item: só no dia anterior e no dia da consulta, até o horário dela (valid_until).
    Devolve o código do bloqueio quando não dá para criar (a consulta continua registrada)."""
    from sqlalchemy import text

    if not times:
        return "NO_REMINDER_TIMES"
    settings = care._settings()
    w_start, w_end = care._window(settings)
    if any(not (w_start <= care.parse_hhmm(t) <= w_end) for t in times):
        raise CentralValidationError("reminder_times fora da janela de envio")
    tz = care.tz_offset(APPOINTMENT_TZ)
    local_day_before = at.astimezone(tz).date() - timedelta(days=1)
    valid_from = max(now, datetime.combine(local_day_before, time(0, 0), tzinfo=tz).astimezone(timezone.utc))
    if valid_from >= at:
        return "APPOINTMENT_TOO_SOON"
    active_rows = conn.execute(
        text("SELECT local_times, days_of_week FROM wa_care_schedules WHERE patient_ref=:pid AND status='ACTIVE'"),
        {"pid": plan["patient_ref"]},
    ).mappings().fetchall()
    per_day = care.max_distinct_reminder_times_per_day(
        [dict(s) for s in active_rows],
        extra_times=times,
        extra_days=[1, 2, 3, 4, 5, 6, 7],
    )
    if per_day > int(settings.whatsapp_care_plan_max_per_patient_day):
        return "DAILY_LIMIT"
    sid = care.new_id("sch")
    conn.execute(
        text("INSERT INTO wa_care_schedules (schedule_id, patient_ref, care_plan_id, target_kind, target_id, local_times, "
             "days_of_week, timezone, valid_from, valid_until, status, created_by, created_at, updated_at) VALUES "
             "(:sid, :pid, :plan, 'CARE_ITEM', :tid, :times, '1,2,3,4,5,6,7', :tz, :vf, :vu, 'ACTIVE', :by, :now, :now)"),
        {"sid": sid, "pid": plan["patient_ref"], "plan": plan["care_plan_id"], "tid": item_id, "times": ",".join(times),
         "tz": APPOINTMENT_TZ, "vf": care.iso(valid_from), "vu": care.iso(at), "by": actor, "now": care.iso(now)},
    )
    return None


def appointment_command(care_plan_id: str, care_plan_item_id: str, body: Dict[str, Any], *, engine=None) -> Dict[str, Any]:
    """CONFIRM, RESCHEDULE ou CANCEL da consulta/visita de um item do plano (território conferido na transação)."""
    from sqlalchemy import text
    from src.ops.central_store import appointment_schema_ready_conn

    care = _care()
    plan_id = _id(care_plan_id, "care_plan_id")
    item_id = _id(care_plan_item_id, "care_plan_item_id")
    command = _one(body.get("command"), APPOINTMENT_COMMANDS, "command")
    actor = _actor(body.get("actor_ref"))
    correlation = _id(body.get("correlation_id"), "correlation_id")
    scopes = _scopes(body.get("territories"))
    expected = _version(body.get("expected_version"))
    if expected is None:
        raise CentralValidationError("expected_version obrigatório")
    expected_revision = body.get("expected_revision")
    if command != "CONFIRM":
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 1:
            raise CentralValidationError("expected_revision obrigatório")
    elif expected_revision is not None and (not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0):
        raise CentralValidationError("expected_revision inválido")
    note = _note(body.get("note"))
    if command == "CANCEL":
        for key in ("scheduled_at", "location", "protocol", "reminder_times"):
            if body.get(key) is not None:
                raise CentralValidationError(f"{key} não vale para CANCEL")
        at = location = protocol = None
        times: List[str] = []
    else:
        at = _appointment_at(body.get("scheduled_at"))
        location = _location(care, body.get("location"), required=True)
        protocol = _protocol(care, body.get("protocol"))
        times = _reminder_times(care, body.get("reminder_times"))
    engine = engine or _engine()

    def result(_conn, plan_version: int, event_id: str, replayed: bool, state: Optional[str], revision: int,
               blocked: List[str]) -> Dict[str, Any]:
        return {"care_plan_id": plan_id, "care_plan_item_id": item_id, "status": state or "NONE", "version": plan_version,
                "event_id": event_id, "replayed": replayed, "event_revision": revision, "blocked_reasons": blocked}

    def tx():
        with engine.begin() as conn:
            _require_details(conn)
            if not appointment_schema_ready_conn(conn):
                raise OperationalDbUnavailable("migração 015 ausente")
            previous = _replayed(conn, correlation, "CARE_PLAN")
            if previous:
                if previous["entity_id"] != plan_id:
                    raise CentralConflict("correlation_id já usado em outro registro")
                plan_row = conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id}).mappings().fetchone()
                it = conn.execute(text("SELECT event_state, event_revision FROM wa_care_plan_items WHERE care_plan_item_id=:id"),
                                  {"id": item_id}).mappings().fetchone()
                blocked = _reminder_blocks(conn, care, dict(plan_row), item_id, utcnow()) if it and it["event_state"] != "CANCELLED" else []
                return result(conn, int(plan_row["plan_version"]), previous["event_id"], True, it["event_state"] if it else None,
                              int(it["event_revision"] or 0) if it else 0, blocked)
            plan_row = conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id}).mappings().fetchone()
            plan = dict(plan_row) if plan_row else None
            pid = _plan_patient(conn, care, plan) if plan else None
            e = _enrollment(conn, pid) if pid else None
            if not e or not in_territory(scopes, e["municipality_id"], e["ubs_id"], e["microarea_id"]):
                raise CentralNotFound("plano não encontrado")
            item_row = conn.execute(text("SELECT * FROM wa_care_plan_items WHERE care_plan_item_id=:id"), {"id": item_id}).mappings().fetchone()
            if not item_row or item_row["care_plan_id"] != plan_id:
                raise CentralNotFound("item não encontrado")
            item = dict(item_row)
            if item["care_type"] not in APPOINTMENT_TYPES:
                raise CentralValidationError("item não é consulta nem visita")
            current = int(plan["plan_version"] or 1)
            if expected != current:
                raise CentralConflict("versão do plano mudou")
            if plan["status"] == "COMPLETED":
                raise CentralConflict("plano concluído")
            state = item.get("event_state")
            revision = int(item.get("event_revision") or 0)
            if command == "CONFIRM":
                if state in ("CONFIRMED", "RESCHEDULED"):
                    raise CentralConflict("consulta já confirmada; use remarcar")
                if item["status"] == "COMPLETED":
                    raise CentralConflict("item concluído")
                if expected_revision is not None and expected_revision != revision:
                    raise CentralConflict("consulta mudou")
            else:
                if state not in ("CONFIRMED", "RESCHEDULED"):
                    raise CentralConflict("não há consulta confirmada")
                if expected_revision != revision:
                    raise CentralConflict("consulta mudou")
                if command == "RESCHEDULE" and item["status"] == "COMPLETED":
                    raise CentralConflict("item concluído")
            now = utcnow()
            now_iso = _iso(now)
            updated = conn.execute(text("UPDATE wa_care_plans SET plan_version=plan_version+1, updated_at=:now "
                                        "WHERE care_plan_id=:id AND plan_version=:v"), {"now": now_iso, "id": plan_id, "v": current})
            if updated.rowcount != 1:
                raise CentralConflict("versão do plano mudou")
            # Agenda e lembretes da consulta anterior saem SEMPRE antes de qualquer mudança (nada da data antiga sai).
            care._schedules_to(conn, "target_kind='CARE_ITEM' AND target_id=:id", {"id": item_id}, "CANCELLED")
            care._cancel_open_dispatches(
                conn, "schedule_id IN (SELECT schedule_id FROM wa_care_schedules WHERE target_kind='CARE_ITEM' AND target_id=:id)",
                {"id": item_id}, f"appointment_{command.lower()}")
            new_state = APPOINTMENT_STATES[command]
            new_revision = revision + 1
            blocked: List[str] = []
            if command == "CANCEL":
                # Cancelada: sem confirmação vigente (o item NÃO é concluído; protocolo/data ficam só como histórico).
                upd = conn.execute(text(
                    "UPDATE wa_care_plan_items SET event_state='CANCELLED', event_confirmed_at=NULL, event_revision=:rev, "
                    "event_recorded_by=:actor, updated_at=:now WHERE care_plan_item_id=:id AND event_revision=:old"),
                    {"rev": new_revision, "actor": actor, "now": now_iso, "id": item_id, "old": revision})
            else:
                official = protocol or (item.get("official_event_id") if command == "RESCHEDULE" else None) \
                    or f"central-apt-{uuid.uuid4().hex[:16]}"
                content_aad = f"wa_care_plan_items.patient_content:{item_id}"
                content = care._open(item.get("patient_content_enc"), content_aad)
                approved = bool(content and item.get("content_approved_by") and item.get("content_approved_at"))
                content_sql, params = "", {}
                if not approved:
                    default = APPOINTMENT_DEFAULT_CONTENT[item["care_type"]]
                    content_version = int(item.get("content_version") or 1) + (1 if content and content != default else 0)
                    content_sql = (", patient_content_enc=:content, content_version=:cver, content_approved_by=:actor, "
                                   "content_approved_at=:now")
                    params = {"content": care._seal(default, content_aad), "cver": content_version}
                upd = conn.execute(text(
                    "UPDATE wa_care_plan_items SET official_event_id=:ev, event_confirmed_at=:now, event_when_enc=:when, "
                    "event_scheduled_at=:at, event_location_enc=:loc, event_state=:st, event_revision=:rev, event_recorded_by=:actor, "
                    f"updated_at=:now{content_sql} WHERE care_plan_item_id=:id AND event_revision=:old"),
                    {"ev": official, "now": now_iso, "when": care._seal(_when_text(care, at, location), f"wa_care_plan_items.event_when:{item_id}"),
                     "at": care.iso(at), "loc": care._seal(location, f"wa_care_plan_items.event_location:{item_id}"), "st": new_state,
                     "rev": new_revision, "actor": actor, "id": item_id, "old": revision, **params})
            if upd.rowcount != 1:
                raise CentralConflict("consulta mudou")
            if command != "CANCEL":
                code = _create_appointment_schedule(conn, care, plan, item_id, times, at, actor, now)
                plan["plan_version"] = current + 1
                blocked = _reminder_blocks(conn, care, plan, item_id, now)
                if code and code not in blocked:
                    blocked.insert(0, code)
            event_id = _primary(conn, entity_type="CARE_PLAN", entity_id=plan_id, action=APPOINTMENT_ACTIONS[command],
                                command=f"{command}_APPOINTMENT", actor=actor, correlation_id=correlation,
                                reason_code=item["care_type"], note=note, at=now)
            return result(conn, current + 1, event_id, False, new_state, new_revision, blocked)

    return _run(tx)
