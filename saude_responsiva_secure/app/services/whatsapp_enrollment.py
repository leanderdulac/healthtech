"""Lembretes de medicamento a partir do cadastro ACS.

Governança (docs/integrations/WHATSAPP_CARE_PLAN_SMCLICK.md):
- ACS não concilia medicação. POST/PATCH com opt-in grava consentimento, seleção,
  plano DRAFT de origem ACS_ENROLLMENT e medicações NÃO conciliadas.
- Lembrete ativo só depois do comando da enfermagem/BFF
  ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT, com reconciled_by profissional.
- Nenhuma mensagem sai sem consentimento GRANTED e sem as flags do canal.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Dict, List, Mapping, Optional

from app.services import whatsapp_care as care
from src.acs.medication_schedule import reminder_times_for, send_window

logger = logging.getLogger(__name__)

PLAN_ORIGIN = "ACS_ENROLLMENT"
OPT_IN_EVIDENCE = "ACS_ENROLLMENT_OPT_IN"
IDENTITY_METHOD = "ACS_IN_PERSON_TABLET"
SOURCE = "ACS_ENROLLMENT"
COMMANDS = frozenset(
    {
        "SYNC_FROM_ENROLLMENT",
        "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT",
    }
)

_PHONE_E164 = re.compile(r"^\+[1-9]\d{9,14}$")


def safe_actor(actor: Optional[str]) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:\-]", "", str(actor or ""))
    if len(cleaned) >= 3:
        return cleaned[:128]
    return "care-write"


def to_e164_br(phone: Optional[str]) -> Optional[str]:
    raw = str(phone or "").strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        candidate = "+" + digits
    elif digits.startswith("55") and len(digits) in (12, 13):
        candidate = "+" + digits
    elif len(digits) in (10, 11):
        candidate = "+55" + digits
    else:
        return None
    return candidate if _PHONE_E164.fullmatch(candidate) else None


def mask_phone(phone: Optional[str]) -> Optional[str]:
    if not phone:
        return None
    return care._mask_phone(phone)


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}-{digest}"


def plan_id_for(patient_id: str) -> str:
    return _stable_id("acs-plan", patient_id)


def medication_id_for(patient_id: str, name: str, dosage: str) -> str:
    return _stable_id("acs-med", patient_id, name.strip().lower(), dosage.strip().lower())


def _instruction(item: Mapping[str, Any]) -> str:
    name = str(item.get("name") or "").strip()
    dosage = str(item.get("dosage") or "").strip()
    text = f"{name}: {dosage}".strip(": ").strip()
    text = re.sub(r"(https?://|www\.)\S+", "", text, flags=re.IGNORECASE).strip()
    return text[:200]


def _schema_ready() -> bool:
    try:
        return bool(care.schema_ready())
    except Exception:
        return False


def _active_consents(patient_id: str) -> List[Dict[str, Any]]:
    pref = care.patient_ref(patient_id)
    engine = care.require_schema()
    from sqlalchemy import text

    with engine.connect() as conn:
        rows = care._rows(
            conn.execute(
                text("SELECT * FROM wa_care_consents WHERE patient_ref=:pid AND status='GRANTED'"),
                {"pid": pref},
            )
        )
    return rows


def _ensure_selection(patient_id: str, actor: str) -> Dict[str, Any]:
    pref = care.patient_ref(patient_id)
    engine = care.require_schema()
    from sqlalchemy import text

    with engine.connect() as conn:
        active = care._active_selection(conn, pref)
    if active:
        return {"selection_id": active["selection_id"], "status": "ACTIVE", "replayed": True}
    return care.select_patient(
        {"patient_id": patient_id, "priority": "STANDARD", "selected_by": actor},
        actor,
    )


def _ensure_consent(
    *,
    patient_id: str,
    role: str,
    phone: str,
    actor: str,
    evidence: str,
    authorized_name: Optional[str],
) -> Dict[str, Any]:
    existing = [
        c
        for c in _active_consents(patient_id)
        if c.get("recipient_role") == role and "MEDICATION" in str(c.get("content_scopes") or "")
    ]
    if existing:
        return {"consent_id": existing[0]["consent_id"], "recipient_role": role, "status": "GRANTED", "replayed": True}
    payload = {
        "patient_id": patient_id,
        "recipient_role": role,
        "recipient_phone_e164": phone,
        "authorized_patient_name": authorized_name,
        "content_scopes": ["MEDICATION"],
        "consent_evidence": evidence,
        "identity_verified_by": actor,
        "identity_verification_method": IDENTITY_METHOD,
    }
    return care.grant_consent(payload, actor)


def apply_opt_in(
    *,
    patient: Mapping[str, Any],
    opt_in: Mapping[str, Any],
    actor: str,
) -> Dict[str, Any]:
    """Registra consentimento e seleção. Não ativa lembrete e não envia mensagem."""
    result: Dict[str, Any] = {
        "granted": bool(opt_in.get("granted")),
        "consents": [],
        "selection": None,
        "blocked_reasons": [],
        "schema_ready": _schema_ready(),
    }
    if not result["granted"]:
        return result
    if not result["schema_ready"]:
        result["blocked_reasons"].append("whatsapp_schema_unavailable")
        return result
    patient_id = str(patient.get("patient_id") or "")
    role = str(opt_in.get("recipient_role") or "").strip().upper() or None
    evidence = str(opt_in.get("evidence") or "").strip() or OPT_IN_EVIDENCE
    if len(evidence) < 5:
        evidence = OPT_IN_EVIDENCE
    patient_phone = to_e164_br(patient.get("phone"))
    caregiver_phone = to_e164_br(patient.get("caregiver_phone"))
    wanted: List[str] = []
    if role in (None, "PATIENT", "BOTH") and patient_phone:
        wanted.append("PATIENT")
    if role in (None, "CAREGIVER", "BOTH") and caregiver_phone:
        wanted.append("CAREGIVER")
    if role == "PATIENT" and not patient_phone:
        result["blocked_reasons"].append("patient_phone_missing")
    if role == "CAREGIVER" and not caregiver_phone:
        result["blocked_reasons"].append("caregiver_phone_missing")
    if role == "BOTH":
        if not patient_phone:
            result["blocked_reasons"].append("patient_phone_missing")
        if not caregiver_phone:
            result["blocked_reasons"].append("caregiver_phone_missing")
    if not wanted:
        if "patient_phone_missing" not in result["blocked_reasons"] and "caregiver_phone_missing" not in result["blocked_reasons"]:
            result["blocked_reasons"].append("no_valid_phone")
        return result
    actor_id = safe_actor(actor)
    try:
        result["selection"] = _ensure_selection(patient_id, actor_id)
        display = str(patient.get("display_name") or "").strip() or None
        for rec in wanted:
            phone = patient_phone if rec == "PATIENT" else caregiver_phone
            name = display if rec == "CAREGIVER" else None
            if rec == "CAREGIVER" and not name:
                result["blocked_reasons"].append("caregiver_requires_patient_name")
                continue
            result["consents"].append(
                _ensure_consent(
                    patient_id=patient_id,
                    role=rec,
                    phone=phone or "",
                    actor=actor_id,
                    evidence=evidence,
                    authorized_name=name,
                )
            )
    except care.CareConflict:
        result["selection"] = result["selection"] or {"status": "ACTIVE", "replayed": True}
    except Exception as exc:
        logger.warning("WhatsApp opt-in do cadastro não aplicado (%s)", type(exc).__name__)
        result["blocked_reasons"].append("opt_in_apply_failed")
    return result


def _ensure_draft_plan(patient_id: str, actor: str) -> Dict[str, Any]:
    plan_id = plan_id_for(patient_id)
    engine = care.require_schema()
    from sqlalchemy import text

    with engine.connect() as conn:
        existing = care._row(
            conn.execute(text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"), {"id": plan_id})
        )
    if existing:
        return care._plan_out(existing)
    return care.upsert_plan(
        {
            "care_plan_id": plan_id,
            "patient_id": patient_id,
            "origin": PLAN_ORIGIN,
            "status": "DRAFT",
            "responsible_professional_id": safe_actor(actor),
            "plan_version": 1,
            "timezone": "America/Sao_Paulo",
        },
        actor,
    )


def sync_medications_from_enrollment(
    patient: Mapping[str, Any],
    *,
    actor: str,
    reconcile: bool = False,
    reconciled_by: Optional[str] = None,
) -> Dict[str, Any]:
    """Cria/atualiza plano e medicações. reconcile=True só no comando da enfermagem."""
    patient_id = str(patient.get("patient_id") or "")
    meds = patient.get("medications") or []
    out: Dict[str, Any] = {
        "plan": None,
        "medications": [],
        "schedules": [],
        "blocked_reasons": [],
        "schema_ready": _schema_ready(),
    }
    if not out["schema_ready"]:
        out["blocked_reasons"].append("whatsapp_schema_unavailable")
        return out
    if not isinstance(meds, list) or not meds:
        out["blocked_reasons"].append("enrollment_medications_missing")
        return out
    actor_id = safe_actor(actor)
    plan = _ensure_draft_plan(patient_id, actor_id)
    out["plan"] = plan
    now = care.iso(care.utcnow())
    professional = (reconciled_by or "").strip() or None
    if reconcile and not professional:
        out["blocked_reasons"].append("reconciled_by_required")
        return out
    if reconcile:
        try:
            _ensure_selection(patient_id, professional or actor_id)
        except Exception:
            out["blocked_reasons"].append("whatsapp_selection_required")
            return out
        current_version = int(plan.get("plan_version") or 1)
        plan = care.upsert_plan(
            {
                "care_plan_id": plan["care_plan_id"],
                "patient_id": patient_id,
                "origin": PLAN_ORIGIN,
                "status": "ACTIVE",
                "responsible_professional_id": professional,
                "plan_version": current_version if plan.get("status") == "ACTIVE" else current_version + 1,
                "timezone": plan.get("timezone") or "America/Sao_Paulo",
            },
            actor_id,
        )
        out["plan"] = plan
    pending_schedules: List[Dict[str, Any]] = []
    for item in meds:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        dosage = str(item.get("dosage") or "").strip()
        if not name and not dosage:
            continue
        entry_id = medication_id_for(patient_id, name, dosage)
        as_needed = bool(item.get("as_needed"))
        instruction = _instruction(item)
        payload = {
            "official_orientation_ref": entry_id,
            "instruction_text": instruction,
            "as_needed": as_needed,
            "source": SOURCE,
            "status": "ACTIVE",
            "valid_from": now,
            "reconciled_by": professional if reconcile else None,
            "reconciled_at": now if reconcile else None,
        }
        saved = care.upsert_medication(plan["care_plan_id"], entry_id, payload, actor_id)
        times = reminder_times_for(item)
        days = item.get("days_of_week") or [1, 2, 3, 4, 5, 6, 7]
        saved_out = {
            **saved,
            "name": name,
            "dosage": dosage,
            "as_needed": as_needed,
            "times": times,
            "days_of_week": days,
            "times_source": "explicit" if item.get("times") else ("inferred" if times else "unrecognized"),
        }
        out["medications"].append(saved_out)
        if not reconcile or as_needed or not times:
            continue
        pending_schedules.append(
            {
                "patient_id": patient_id,
                "care_plan_id": plan["care_plan_id"],
                "target_kind": "MEDICATION",
                "target_id": entry_id,
                "local_times": times,
                "days_of_week": days,
                "valid_from": now,
                "created_by": professional,
            }
        )
    for payload in pending_schedules:
        try:
            out["schedules"].append(care.create_schedule(payload, actor_id))
        except care.CareConflict:
            out["schedules"].append({"target_id": payload["target_id"], "status": "ACTIVE", "replayed": True})
        except care.CareValidationError as exc:
            out["blocked_reasons"].append(str(exc))
    return out


def after_acs_write(patient: Mapping[str, Any], data: Mapping[str, Any], actor: str) -> None:
    """Hook do POST/PATCH ACS. Falha do canal não desfaz o cadastro."""
    opt_in = data.get("whatsapp_reminders_opt_in")
    if not isinstance(opt_in, Mapping):
        return
    try:
        applied = apply_opt_in(patient=patient, opt_in=opt_in, actor=actor)
        if applied.get("granted") and patient.get("medications"):
            sync_medications_from_enrollment(patient, actor=actor, reconcile=False)
    except Exception as exc:
        logger.warning("Sincronização WhatsApp do cadastro ACS ignorada (%s)", type(exc).__name__)


def overview(patient: Mapping[str, Any]) -> Dict[str, Any]:
    patient_id = str(patient.get("patient_id") or "")
    meds = patient.get("medications") if isinstance(patient.get("medications"), list) else []
    opt_in = patient.get("whatsapp_reminders_opt_in") if isinstance(patient.get("whatsapp_reminders_opt_in"), Mapping) else None
    patient_phone = to_e164_br(patient.get("phone"))
    caregiver_phone = to_e164_br(patient.get("caregiver_phone"))
    start, end = send_window()
    enrollment_meds = []
    for item in meds or []:
        if not isinstance(item, Mapping):
            continue
        times = reminder_times_for(item)
        enrollment_meds.append(
            {
                "name": item.get("name") or "",
                "dosage": item.get("dosage") or "",
                "as_needed": bool(item.get("as_needed")),
                "times": item.get("times") or times,
                "days_of_week": item.get("days_of_week") or [1, 2, 3, 4, 5, 6, 7],
                "times_source": "explicit" if item.get("times") else ("inferred" if times else "unrecognized"),
                "schedulable": (not bool(item.get("as_needed"))) and bool(times),
            }
        )
    ready = _schema_ready()
    consents = []
    selected = False
    plan = None
    preview = None
    if ready:
        try:
            consents = [
                {
                    "consent_id": c["consent_id"],
                    "recipient_role": c["recipient_role"],
                    "status": c["status"],
                    "content_scopes": str(c.get("content_scopes") or "").split(","),
                }
                for c in _active_consents(patient_id)
            ]
            pref = care.patient_ref(patient_id)
            engine = care.require_schema()
            from sqlalchemy import text

            with engine.connect() as conn:
                selected = bool(care._active_selection(conn, pref))
                row = care._row(
                    conn.execute(
                        text("SELECT * FROM wa_care_plans WHERE care_plan_id=:id"),
                        {"id": plan_id_for(patient_id)},
                    )
                )
            if row:
                plan = care._plan_out(row)
            preview = care.preview_patient(patient_id)
        except Exception as exc:
            logger.warning("Overview WhatsApp indisponível (%s)", type(exc).__name__)
    granted_consents = [c for c in consents if c.get("status") == "GRANTED"]
    blocked = []
    if not ready:
        blocked.append("whatsapp_schema_unavailable")
    if not enrollment_meds:
        blocked.append("enrollment_medications_missing")
    if not granted_consents:
        blocked.append("whatsapp_consent_missing")
    if not patient_phone and not caregiver_phone:
        blocked.append("no_valid_phone")
    if any(m["times_source"] == "unrecognized" and not m["as_needed"] for m in enrollment_meds):
        blocked.append("medication_times_unrecognized")
    return {
        "ok": True,
        "patient_id": patient_id,
        "schema_ready": ready,
        "send_window": {"start": start, "end": end},
        "opt_in": opt_in,
        "phones": {
            "patient_ready": bool(patient_phone),
            "caregiver_ready": bool(caregiver_phone),
            "patient_masked": mask_phone(patient_phone),
            "caregiver_masked": mask_phone(caregiver_phone),
        },
        "enrollment_medications": enrollment_meds,
        "selected": selected,
        "consents": consents,
        "acs_plan": plan,
        "preview": preview,
        "can_activate": ready and bool(enrollment_meds) and bool(granted_consents) and bool(patient_phone or caregiver_phone),
        "activation_requires": "nurse_or_physician_reconciliation",
        "blocked_reasons": blocked,
        "governance": {
            "acs_cannot_reconcile": True,
            "plan_from_acs_starts_as": "DRAFT",
            "reminders_require": "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT",
        },
    }


def run_command(patient: Mapping[str, Any], body: Mapping[str, Any], actor: str) -> Dict[str, Any]:
    command = str(body.get("command") or "").strip()
    if command not in COMMANDS:
        raise care.CareValidationError("command inválido.")
    opt_in = patient.get("whatsapp_reminders_opt_in") if isinstance(patient.get("whatsapp_reminders_opt_in"), Mapping) else None
    if opt_in and opt_in.get("granted"):
        apply_opt_in(patient=patient, opt_in=opt_in, actor=actor)
    reconcile = command == "ACTIVATE_MEDICATION_REMINDERS_FROM_ENROLLMENT"
    synced = sync_medications_from_enrollment(
        patient,
        actor=actor,
        reconcile=reconcile,
        reconciled_by=body.get("reconciled_by"),
    )
    return {"ok": True, "command": command, "result": synced, "overview": overview(patient)}
