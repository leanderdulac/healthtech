"""Internação/alta e cadastro informativo de profissionais feitos pelo tablet do ACS.

Mesmas regras de `store`:
- autorização territorial no WHERE antes de LIMIT/OFFSET e do COUNT;
- toda escrita passa por `store.run_idempotent` (chamado nas rotas), na mesma transação;
- auditoria com referências em hash; nada de PHI em log;
- textos clínicos/pessoais cifrados (R8) quando a chave existe.

Escopo:
- Internação/alta: microárea da lotação (mesmo escopo do paciente). Um episódio em aberto
  por paciente. A alta não cria transição nem plano de cuidado: o episódio DISCHARGED é o
  insumo da frente de transições de cuidado.
- Profissionais: UBS da lotação (município + UBS). É um VÍNCULO INFORMATIVO da equipe:
  não cria conta, papel, capability, convite nem lotação. Acesso continua só por convite
  (acs_invites / painel com acs:invite:manage).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from src.acs import store
from src.acs.auth import AcsPrincipal
from src.acs.store import AcsError, _audit, _engine, _iso, _open, _rows, _seal, _ts, ref_hash

HOSPITALIZATION_STATUSES = ("HOSPITALIZED", "DISCHARGED")
PROFESSIONAL_ROLES = ("Médico", "ACS", "Enfermeiro", "Técnico de enfermagem", "Recepcionista", "Dentista", "Outro")
EMPLOYMENT_TYPES = ("Efetivo", "Contratado", "Temporário", "Terceirizado", "Residente", "Outro")
_DIGITS = re.compile(r"\D")

_HOSP_COLUMNS = (
    "hospitalization_id, patient_id, municipality_id, ubs_id, microarea_id, status, admitted_at, "
    "discharged_at, admission, discharge, version, created_at, updated_at"
)
_PROF_COLUMNS = (
    "professional_id, municipality_id, ubs_id, personal, role, employment, cnes, ine, version, created_at, updated_at"
)
_ADMISSION_FIELDS = ("hospital_label", "unit_label", "admission_reason", "diagnoses")
_DISCHARGE_FIELDS = ("current_state", "symptoms", "ac_classification", "medication_update_notes")


def _clean_text(value: Any) -> str | None:
    text_value = str(value).strip() if value is not None else ""
    return text_value or None


def _seal_json(obj: Mapping[str, Any], aad: str) -> str:
    return _seal(json.dumps(dict(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False), aad) or ""


def _open_json(value: Any, aad: str) -> dict[str, Any]:
    if not value:
        return {}
    opened = _open(value, aad)
    try:
        parsed = json.loads(opened)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ------------------------------------------------------------------ internação / alta


def _hospitalization_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    admission = _open_json(row.get("admission"), "acs_hospitalization.admission")
    discharge = _open_json(row.get("discharge"), "acs_hospitalization.discharge")
    out: dict[str, Any] = {
        "hospitalization_id": row["hospitalization_id"],
        "patient_id": row["patient_id"],
        "municipality_id": row["municipality_id"],
        "ubs_id": row["ubs_id"],
        "microarea_id": row["microarea_id"],
        "status": row["status"],
        "admitted_at": _iso(row.get("admitted_at")),
        "discharged_at": _iso(row.get("discharged_at")),
        "version": int(row.get("version") or 1),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }
    for f in _ADMISSION_FIELDS:
        out[f] = admission.get(f)
    for f in _DISCHARGE_FIELDS:
        out[f] = discharge.get(f)
    return out


def _visible_hospitalization(conn, principal: AcsPrincipal, hospitalization_id: str) -> dict[str, Any] | None:
    from sqlalchemy import text

    where, params = store._territory_where(principal)
    row = conn.execute(
        text(f"SELECT {_HOSP_COLUMNS} FROM acs_hospitalizations WHERE hospitalization_id = :hid AND {where}"),
        {**params, "hid": hospitalization_id},
    ).fetchone()
    return dict(row._mapping) if row else None


def list_hospitalizations(
    principal: AcsPrincipal, patient_id: str | None, limit: int, offset: int
) -> tuple[list[dict[str, Any]], int]:
    from sqlalchemy import text

    where, params = store._territory_where(principal)
    if patient_id:
        where = f"{where} AND patient_id = :pid"
        params = {**params, "pid": patient_id}
    try:
        with _engine().connect() as conn:
            total = int(conn.execute(text(f"SELECT COUNT(*) FROM acs_hospitalizations WHERE {where}"), params).scalar_one())
            rows = _rows(conn.execute(
                text(
                    f"SELECT {_HOSP_COLUMNS} FROM acs_hospitalizations WHERE {where} "
                    "ORDER BY admitted_at DESC, hospitalization_id ASC LIMIT :limit OFFSET :offset"
                ),
                {**params, "limit": int(limit), "offset": int(offset)},
            ))
    except AcsError:
        raise
    except Exception as exc:
        store.logger.warning("acs_store list_hospitalizations_failed type=%s", type(exc).__name__)
        raise AcsError(503, "ACS_STORE_UNAVAILABLE") from exc
    return [_hospitalization_from_row(r) for r in rows], total


def start_hospitalization(conn, principal: AcsPrincipal, data: Mapping[str, Any]) -> dict[str, Any]:
    from sqlalchemy import text

    patient_id = str(data.get("patient_id") or "")
    patient = store._visible_patient(conn, principal, patient_id)
    if patient is None:
        raise AcsError(404, "ACS_PATIENT_NOT_FOUND")
    admission = {f: _clean_text(data.get(f)) for f in _ADMISSION_FIELDS}
    if not admission["hospital_label"]:
        raise AcsError(400, "ACS_HOSPITAL_REQUIRED")
    open_row = conn.execute(
        text("SELECT hospitalization_id FROM acs_hospitalizations WHERE patient_id = :pid AND status = 'HOSPITALIZED'"),
        {"pid": patient_id},
    ).fetchone()
    if open_row is not None:
        raise AcsError(409, "ACS_HOSPITALIZATION_ALREADY_OPEN", {"hospitalization_id": open_row[0]})
    hospitalization_id = f"HOS-{uuid.uuid4().hex[:20].upper()}"
    now = _ts(conn)
    conn.execute(
        text(
            "INSERT INTO acs_hospitalizations (hospitalization_id, patient_id, municipality_id, ubs_id, microarea_id, "
            "status, admitted_at, admission, version, created_by, created_at, updated_at) VALUES "
            "(:hid, :pid, :m, :u, :a, 'HOSPITALIZED', :now, :adm, 1, :actor, :now, :now)"
        ),
        {
            "hid": hospitalization_id, "pid": patient_id, "m": patient["municipality_id"], "u": patient["ubs_id"],
            "a": patient["microarea_id"], "now": now,
            "adm": _seal_json(admission, "acs_hospitalization.admission"), "actor": principal.actor_ref,
        },
    )
    _audit(conn, principal.actor_ref, "hospitalization.start", "hospitalization", ref_hash("hos", hospitalization_id), "ok")
    row = _visible_hospitalization(conn, principal, hospitalization_id)
    assert row is not None
    return _hospitalization_from_row(row)


def discharge_hospitalization(conn, principal: AcsPrincipal, hospitalization_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
    from sqlalchemy import text

    current = _visible_hospitalization(conn, principal, hospitalization_id)
    if current is None:
        raise AcsError(404, "ACS_HOSPITALIZATION_NOT_FOUND")
    if current["status"] != "HOSPITALIZED":
        raise AcsError(409, "ACS_HOSPITALIZATION_STATE_CONFLICT", {"status": current["status"]})
    discharge = {f: _clean_text(data.get(f)) for f in _DISCHARGE_FIELDS}
    where, params = store._territory_where(principal)
    now = _ts(conn)
    result = conn.execute(
        text(
            "UPDATE acs_hospitalizations SET status = 'DISCHARGED', discharged_at = :now, discharge = :dis, "
            "discharged_by = :actor, version = version + 1, updated_at = :now "
            f"WHERE hospitalization_id = :hid AND version = :version AND status = 'HOSPITALIZED' AND {where}"
        ),
        {
            **params, "now": now, "dis": _seal_json(discharge, "acs_hospitalization.discharge"),
            "actor": principal.actor_ref, "hid": hospitalization_id, "version": current["version"],
        },
    )
    if result.rowcount != 1:
        raise AcsError(409, "ACS_HOSPITALIZATION_STATE_CONFLICT")
    _audit(conn, principal.actor_ref, "hospitalization.discharge", "hospitalization", ref_hash("hos", hospitalization_id), "ok")
    row = _visible_hospitalization(conn, principal, hospitalization_id)
    assert row is not None
    return _hospitalization_from_row(row)


# ------------------------------------------------------------------ profissionais (vínculo informativo)


def _units(principal: AcsPrincipal) -> tuple[tuple[str, str], ...]:
    return tuple(dict.fromkeys((t.municipality_id, t.ubs_id) for t in principal.assignments))


def _unit_where(principal: AcsPrincipal) -> tuple[str, dict[str, Any]]:
    units = _units(principal)
    if not units:
        return "1 = 0", {}
    parts, params = [], {}
    for i, (m, u) in enumerate(units):
        parts.append(f"(municipality_id = :pm{i} AND ubs_id = :pu{i})")
        params.update({f"pm{i}": m, f"pu{i}": u})
    return "(" + " OR ".join(parts) + ")", params


def mask_cpf(cpf: str) -> str:
    digits = _DIGITS.sub("", cpf or "")
    if len(digits) != 11:
        return "***"
    return f"***.***.*{digits[7:9]}-{digits[9:]}"


def _cpf_ref(cpf: str) -> str:
    crypto = store._crypto()
    if crypto is not None:
        return crypto.blind_index(cpf, context="acs_professional.cpf")
    return ref_hash("cpf", cpf)


def _professional_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    personal = _open_json(row.get("personal"), "acs_professional.personal")
    return {
        "professional_id": row["professional_id"],
        "municipality_id": row["municipality_id"],
        "ubs_id": row["ubs_id"],
        "display_name": personal.get("display_name"),
        "cpf_masked": mask_cpf(str(personal.get("cpf") or "")),
        "mother_name": personal.get("mother_name"),
        "phone": personal.get("phone"),
        "role": row["role"],
        "employment": row["employment"],
        "cnes": row["cnes"],
        "ine": row["ine"],
        "kind": "INFORMATIONAL_LINK",
        "access_granted": False,
        "version": int(row.get("version") or 1),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _visible_professional(conn, principal: AcsPrincipal, professional_id: str) -> dict[str, Any] | None:
    from sqlalchemy import text

    where, params = _unit_where(principal)
    row = conn.execute(
        text(f"SELECT {_PROF_COLUMNS} FROM acs_team_professionals WHERE professional_id = :prid AND {where}"),
        {**params, "prid": professional_id},
    ).fetchone()
    return dict(row._mapping) if row else None


def list_professionals(principal: AcsPrincipal, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    from sqlalchemy import text

    where, params = _unit_where(principal)
    try:
        with _engine().connect() as conn:
            total = int(conn.execute(text(f"SELECT COUNT(*) FROM acs_team_professionals WHERE {where}"), params).scalar_one())
            rows = _rows(conn.execute(
                text(
                    f"SELECT {_PROF_COLUMNS} FROM acs_team_professionals WHERE {where} "
                    "ORDER BY updated_at DESC, professional_id ASC LIMIT :limit OFFSET :offset"
                ),
                {**params, "limit": int(limit), "offset": int(offset)},
            ))
    except AcsError:
        raise
    except Exception as exc:
        store.logger.warning("acs_store list_professionals_failed type=%s", type(exc).__name__)
        raise AcsError(503, "ACS_STORE_UNAVAILABLE") from exc
    return [_professional_from_row(r) for r in rows], total


def _check_categories(data: Mapping[str, Any]) -> None:
    if "role" in data and data["role"] not in PROFESSIONAL_ROLES:
        raise AcsError(400, "ACS_PROFESSIONAL_ROLE_INVALID")
    if "employment" in data and data["employment"] not in EMPLOYMENT_TYPES:
        raise AcsError(400, "ACS_PROFESSIONAL_EMPLOYMENT_INVALID")


def create_professional(conn, principal: AcsPrincipal, data: Mapping[str, Any]) -> dict[str, Any]:
    from sqlalchemy import text

    units = _units(principal)
    m = data.get("municipality_id") or (units[0][0] if units else "")
    u = data.get("ubs_id") or (units[0][1] if units else "")
    if (m, u) not in units:
        raise AcsError(403, "ACS_TERRITORY_FORBIDDEN")
    _check_categories(data)
    cpf = _DIGITS.sub("", str(data.get("cpf") or ""))
    if len(cpf) != 11:
        raise AcsError(400, "ACS_PROFESSIONAL_CPF_INVALID")
    cpf_ref = _cpf_ref(cpf)
    dup = conn.execute(
        text("SELECT professional_id FROM acs_team_professionals WHERE municipality_id = :m AND ubs_id = :u AND cpf_ref = :ref"),
        {"m": m, "u": u, "ref": cpf_ref},
    ).fetchone()
    if dup is not None:
        raise AcsError(409, "ACS_PROFESSIONAL_DUPLICATE")
    personal = {
        "display_name": _clean_text(data.get("display_name")),
        "cpf": cpf,
        "mother_name": _clean_text(data.get("mother_name")),
        "phone": _DIGITS.sub("", str(data.get("phone") or "")),
    }
    professional_id = f"PRO-{uuid.uuid4().hex[:20].upper()}"
    now = _ts(conn)
    conn.execute(
        text(
            "INSERT INTO acs_team_professionals (professional_id, municipality_id, ubs_id, cpf_ref, personal, role, "
            "employment, cnes, ine, version, created_by, updated_by, created_at, updated_at) VALUES "
            "(:prid, :m, :u, :ref, :personal, :role, :emp, :cnes, :ine, 1, :actor, :actor, :now, :now)"
        ),
        {
            "prid": professional_id, "m": m, "u": u, "ref": cpf_ref,
            "personal": _seal_json(personal, "acs_professional.personal"),
            "role": data["role"], "emp": data["employment"], "cnes": data["cnes"], "ine": data["ine"],
            "actor": principal.actor_ref, "now": now,
        },
    )
    _audit(conn, principal.actor_ref, "professional.create", "professional", ref_hash("pro", professional_id), "ok")
    row = _visible_professional(conn, principal, professional_id)
    assert row is not None
    return _professional_from_row(row)


def update_professional(
    conn, principal: AcsPrincipal, professional_id: str, expected_version: int, changes: Mapping[str, Any]
) -> dict[str, Any]:
    """CPF e UBS não mudam por aqui (outro CPF = outro cadastro)."""
    from sqlalchemy import text

    current = _visible_professional(conn, principal, professional_id)
    if current is None:
        raise AcsError(404, "ACS_PROFESSIONAL_NOT_FOUND")
    if int(current["version"]) != expected_version:
        raise AcsError(409, "ACS_PROFESSIONAL_VERSION_CONFLICT", {"current": _professional_from_row(current)})
    _check_categories(changes)
    if not changes:
        raise AcsError(400, "ACS_EMPTY_PATCH")
    personal = _open_json(current.get("personal"), "acs_professional.personal")
    for f in ("display_name", "mother_name"):
        if f in changes:
            personal[f] = _clean_text(changes[f])
    if "phone" in changes:
        personal["phone"] = _DIGITS.sub("", str(changes["phone"] or ""))
    values = {"personal": _seal_json(personal, "acs_professional.personal")}
    for f in ("role", "employment", "cnes", "ine"):
        if f in changes:
            values[f] = changes[f]
    where, params = _unit_where(principal)
    sets = ", ".join(f"{c} = :{c}" for c in values)
    result = conn.execute(
        text(
            f"UPDATE acs_team_professionals SET {sets}, version = :next, updated_by = :actor, updated_at = :now "
            f"WHERE professional_id = :prid AND version = :expected AND {where}"
        ),
        {**values, **params, "next": expected_version + 1, "actor": principal.actor_ref, "now": _ts(conn),
         "prid": professional_id, "expected": expected_version},
    )
    if result.rowcount != 1:
        raise AcsError(409, "ACS_PROFESSIONAL_VERSION_CONFLICT")
    _audit(conn, principal.actor_ref, "professional.update", "professional", ref_hash("pro", professional_id), "ok")
    row = _visible_professional(conn, principal, professional_id)
    assert row is not None
    return _professional_from_row(row)
