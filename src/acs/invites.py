"""Convites de ACS/enfermeira: cadastro só por indicação (DRAFT, ACS_INVITES_ENABLED).

Fluxo
1. Admin (Leandro/Rafael, sessão admin do painel ou chave `admin`) registra o convite:
   e-mail, nome, lotação (município/UBS/microárea) e validade.
2. O Core cria (ou reaproveita) a usuária no Auth0 com senha aleatória descartada,
   dá o papel `acs` e grava a lotação em `acs_assignments` (mesma tabela da 007).
3. O Core pede ao Auth0 um link de uso único para definir a senha (ticket). O link
   volta UMA vez para o admin copiar; nunca é gravado. Nenhum e-mail/WhatsApp sai
   por padrão (`ACS_INVITE_EMAIL_DELIVERY=false`).
4. No primeiro login no tablet o convite vira ACCEPTED. Convite PENDING vencido
   barra o login (403 ACS_INVITE_EXPIRED) mesmo que ela tenha usado "Esqueci minha senha".
5. Revogar: desliga a lotação no Core (efeito imediato, fail-closed) e, no Auth0,
   tira o papel e bloqueia a conta (melhor esforço; o resultado volta na resposta).

LGPD: só e-mail e nome da profissional, cifrados (R8) quando a chave existe; busca por
índice cego. Auditoria em `acs_audit_events` com referências em hash. Sem dado de paciente.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from src.acs import store
from src.acs.auth import Territory, actor_ref_for_subject
from src.acs.auth0_mgmt import Auth0Directory, Auth0MgmtError, get_directory
from src.acs.config import (
    INVITE_TTL_MAX_HOURS,
    INVITE_TTL_MIN_HOURS,
    invite_default_ttl_hours,
    invite_email_delivery,
    invites_enabled,
    territory_catalog_json,
)
from src.acs.store import UTC, AcsError

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
STATUSES = ("PENDING", "ACCEPTED", "REVOKED", "EXPIRED")
MAX_TERRITORIES = 20

_GATE_CACHE: dict[str, float] = {}
_GATE_TTL = 60.0
_GATE_LOCK = threading.Lock()


def clear_gate_cache() -> None:
    with _GATE_LOCK:
        _GATE_CACHE.clear()


# ------------------------------------------------------------------ utilitários


def normalize_email(value: str) -> str:
    email = str(value or "").strip().lower()
    if not EMAIL_RE.match(email) or ".." in email:
        raise AcsError(400, "ACS_INVITE_EMAIL_INVALID")
    return email


def _email_ref(email: str) -> str:
    crypto = store._crypto()
    if crypto is not None:
        return crypto.blind_index(email, context="acs_invite.email")
    return store.ref_hash("email", email)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _ttl_hours(value: int | None) -> int:
    hours = invite_default_ttl_hours() if value is None else int(value)
    if not INVITE_TTL_MIN_HOURS <= hours <= INVITE_TTL_MAX_HOURS:
        raise AcsError(400, "ACS_INVITE_TTL_INVALID", {"min_hours": INVITE_TTL_MIN_HOURS, "max_hours": INVITE_TTL_MAX_HOURS})
    return hours


def _clean_territories(territories: Iterable[Mapping[str, str]]) -> tuple[Territory, ...]:
    cleaned = tuple(dict.fromkeys(
        store._clean_territory(t.get("municipality_id", ""), t.get("ubs_id", ""), t.get("microarea_id", ""))
        for t in territories
    ))
    if not cleaned or len(cleaned) > MAX_TERRITORIES:
        raise AcsError(400, "ACS_TERRITORY_INVALID")
    return cleaned


def _directory() -> Auth0Directory:
    directory = get_directory()
    if directory is None:
        raise AcsError(503, "ACS_INVITES_NOT_CONFIGURED")
    return directory


def _auth0(fn, *args):
    try:
        return fn(*args)
    except Auth0MgmtError as exc:
        status = 409 if exc.code == "ACS_INVITE_AUTH0_CONFLICT" else 502
        raise AcsError(status, exc.code) from exc


def _invite_ref(invite_id: str) -> str:
    return store.ref_hash("invite", invite_id)


def _effective_status(row: Mapping[str, Any], now: datetime | None = None) -> str:
    status = str(row["status"])
    if status == "PENDING":
        exp = _parse_dt(row.get("expires_at"))
        if exp is not None and exp <= (now or store._now()):
            return "EXPIRED"
    return status


def _present(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "invite_id": row["invite_id"],
        "email": store._open(row["email"], "acs_invite.email"),
        "display_name": store._open(row["display_name"], "acs_invite.display_name"),
        "assignments": json.loads(row["territories"] or "[]"),
        "status": _effective_status(row),
        "expires_at": store._iso(row.get("expires_at")),
        "accepted_at": store._iso(row.get("accepted_at")),
        "revoked_at": store._iso(row.get("revoked_at")),
        "link_count": int(row.get("link_count") or 0),
        "last_link_at": store._iso(row.get("last_link_at")),
        "created_at": store._iso(row.get("created_at")),
    }


_COLUMNS = (
    "invite_id, email_ref, email, display_name, auth0_user_id, actor_ref, territories, status, "
    "expires_at, accepted_at, revoked_at, link_count, last_link_at, created_by, created_at, updated_at"
)


def _get_row(conn, invite_id: str) -> dict[str, Any]:
    from sqlalchemy import text

    rows = store._rows(conn.execute(text(f"SELECT {_COLUMNS} FROM acs_invites WHERE invite_id = :id"), {"id": invite_id}))
    if not rows:
        raise AcsError(404, "ACS_INVITE_NOT_FOUND")
    return rows[0]


def _issue_link(directory: Auth0Directory, user_id: str, email: str, ttl_hours: int) -> dict[str, Any]:
    """Link de uso único (padrão) ou e-mail do Auth0 (só com a flag)."""
    if invite_email_delivery():
        _auth0(directory.send_password_email, email)
        return {"delivery": "email", "link": None}
    link = _auth0(directory.password_ticket, user_id, ttl_hours * 3600)
    return {"delivery": "manual", "link": link}


# ------------------------------------------------------------------ comandos (admin)


def create_invite(
    admin_ref: str,
    email: str,
    display_name: str,
    territories: Iterable[Mapping[str, str]],
    ttl_hours: int | None = None,
) -> dict[str, Any]:
    from sqlalchemy import text

    email = normalize_email(email)
    name = " ".join(str(display_name or "").split())
    if not 2 <= len(name) <= 120:
        raise AcsError(400, "ACS_INVITE_NAME_INVALID")
    cleaned = _clean_territories(territories)
    hours = _ttl_hours(ttl_hours)
    email_ref = _email_ref(email)
    engine = store._engine()

    with engine.connect() as conn:
        open_rows = store._rows(conn.execute(
            text("SELECT invite_id FROM acs_invites WHERE email_ref = :ref AND status <> :revoked"),
            {"ref": email_ref, "revoked": "REVOKED"},
        ))
    if open_rows:
        raise AcsError(409, "ACS_INVITE_EXISTS", {"invite_id": open_rows[0]["invite_id"]})

    invite_id = "INV-" + uuid.uuid4().hex[:20].upper()
    directory = _directory()
    # Auth0 primeiro: se o banco falhar depois, a conta fica sem lotação (= sem acesso).
    user = _auth0(directory.find_user_by_email, email) or _auth0(directory.create_user, email, name, invite_id)
    if user.blocked:
        _auth0(directory.set_blocked, user.user_id, False)
    _auth0(directory.add_acs_role, user.user_id)
    actor_ref = actor_ref_for_subject(user.user_id)

    with engine.begin() as conn:
        now = store._now()
        conn.execute(
            text(
                f"INSERT INTO acs_invites ({_COLUMNS}) VALUES (:id, :ref, :email, :name, :uid, :actor, :terr, :status, "
                ":exp, NULL, NULL, 0, NULL, :by, :now, :now)"
            ),
            {
                "id": invite_id, "ref": email_ref,
                "email": store._seal(email, "acs_invite.email"),
                "name": store._seal(name, "acs_invite.display_name"),
                "uid": store._seal(user.user_id, "acs_invite.auth0_user_id"),
                "actor": actor_ref,
                "terr": json.dumps([t.__dict__ for t in cleaned], sort_keys=True),
                "status": "PENDING",
                "exp": store._ts(conn, now + timedelta(hours=hours)),
                "by": admin_ref, "now": store._ts(conn, now),
            },
        )
        store.set_assignments_conn(conn, actor_ref, cleaned, admin_ref)
        store._audit(conn, admin_ref, "admin.invite.create", "acs_invite", _invite_ref(invite_id), "ok")

    _forget(actor_ref)
    issued = _issue_link(directory, user.user_id, email, hours)
    with engine.begin() as conn:
        _mark_link(conn, invite_id)
        row = _get_row(conn, invite_id)
    out = _present(row)
    out.update(issued)
    out["existing_account"] = bool(user.logins_count)
    return out


def _mark_link(conn, invite_id: str) -> None:
    from sqlalchemy import text

    conn.execute(
        text("UPDATE acs_invites SET link_count = link_count + 1, last_link_at = :now, updated_at = :now WHERE invite_id = :id"),
        {"now": store._ts(conn), "id": invite_id},
    )


def resend_invite(admin_ref: str, invite_id: str, ttl_hours: int | None = None) -> dict[str, Any]:
    """Novo link. PENDING/EXPIRED: renova a validade. ACCEPTED: vira link de redefinição de senha."""
    from sqlalchemy import text

    hours = _ttl_hours(ttl_hours)
    engine = store._engine()
    with engine.connect() as conn:
        row = _get_row(conn, invite_id)
    if row["status"] == "REVOKED":
        raise AcsError(409, "ACS_INVITE_REVOKED")
    user_id = store._open(row["auth0_user_id"], "acs_invite.auth0_user_id")
    email = store._open(row["email"], "acs_invite.email")
    issued = _issue_link(_directory(), user_id, email, hours)
    with engine.begin() as conn:
        if row["status"] == "PENDING":
            conn.execute(
                text("UPDATE acs_invites SET expires_at = :exp, updated_at = :now WHERE invite_id = :id"),
                {"exp": store._ts(conn, store._now() + timedelta(hours=hours)), "now": store._ts(conn), "id": invite_id},
            )
        _mark_link(conn, invite_id)
        store._audit(conn, admin_ref, "admin.invite.resend", "acs_invite", _invite_ref(invite_id), "ok")
        row = _get_row(conn, invite_id)
    _forget(row.get("actor_ref"))
    out = _present(row)
    out.update(issued)
    return out


def revoke_invite(admin_ref: str, invite_id: str) -> dict[str, Any]:
    """Core primeiro (efeito imediato); Auth0 depois, melhor esforço."""
    from sqlalchemy import text

    engine = store._engine()
    with engine.begin() as conn:
        row = _get_row(conn, invite_id)
        if row["status"] != "REVOKED":
            now = store._ts(conn)
            conn.execute(
                text("UPDATE acs_invites SET status = :st, revoked_at = :now, updated_at = :now WHERE invite_id = :id"),
                {"st": "REVOKED", "now": now, "id": invite_id},
            )
            if row.get("actor_ref"):
                store.set_assignments_conn(conn, row["actor_ref"], (), admin_ref)
            store._audit(conn, admin_ref, "admin.invite.revoke", "acs_invite", _invite_ref(invite_id), "ok")
        row = _get_row(conn, invite_id)
    _forget(row.get("actor_ref"))

    auth0_status = "skipped"
    directory = get_directory()
    if directory is not None and row.get("auth0_user_id"):
        user_id = store._open(row["auth0_user_id"], "acs_invite.auth0_user_id")
        try:
            directory.remove_acs_role(user_id)
            directory.set_blocked(user_id, True)
            auth0_status = "blocked"
        except Auth0MgmtError as exc:
            auth0_status = "failed"
            logger.warning("acs_invite revoke_auth0_failed code=%s", exc.code)
            store.audit_standalone(admin_ref, "admin.invite.revoke_auth0", "acs_invite", _invite_ref(invite_id), "failed")
    out = _present(row)
    out["auth0"] = auth0_status
    return out


def list_invites(status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    from sqlalchemy import text

    if status is not None and status not in STATUSES:
        raise AcsError(400, "ACS_INVITE_STATUS_INVALID")
    with store._engine().connect() as conn:
        rows = store._rows(conn.execute(
            text(f"SELECT {_COLUMNS} FROM acs_invites ORDER BY created_at DESC, invite_id ASC LIMIT :limit"),
            {"limit": int(max(1, min(500, limit)))},
        ))
    items = [_present(r) for r in rows]
    return [i for i in items if status is None or i["status"] == status]


# ------------------------------------------------------------------ portão do login do ACS


def _forget(actor_ref: str | None) -> None:
    if actor_ref:
        with _GATE_LOCK:
            _GATE_CACHE.pop(actor_ref, None)


def login_gate(actor_ref: str) -> str | None:
    """Devolve None se o login pode seguir, ou o error_code da negação.

    - sem convite (lotação antiga via PUT /assignments) → segue;
    - só convites REVOKED → ACS_ACCESS_REVOKED (um convite novo em aberto vence);
    - PENDING vencido → ACS_INVITE_EXPIRED;
    - PENDING válido → marca ACCEPTED (primeiro acesso) e segue.
    Com a flag desligada não consulta nada.
    """
    if not invites_enabled():
        return None
    now_mono = time.monotonic()
    with _GATE_LOCK:
        if _GATE_CACHE.get(actor_ref, 0.0) > now_mono:
            return None
    from sqlalchemy import text

    try:
        with store._engine().begin() as conn:
            rows = store._rows(conn.execute(
                text(
                    # O convite em aberto (no máximo um por e-mail) vence o revogado.
                    "SELECT invite_id, status, expires_at FROM acs_invites WHERE actor_ref = :actor "
                    "ORDER BY CASE WHEN status = :revoked THEN 1 ELSE 0 END, created_at DESC, invite_id DESC LIMIT 1"
                ),
                {"actor": actor_ref, "revoked": "REVOKED"},
            ))
            if rows:
                row = rows[0]
                status = _effective_status(row)
                if status == "REVOKED":
                    return "ACS_ACCESS_REVOKED"
                if status == "EXPIRED":
                    return "ACS_INVITE_EXPIRED"
                if status == "PENDING":
                    now = store._ts(conn)
                    conn.execute(
                        text(
                            "UPDATE acs_invites SET status = :st, accepted_at = :now, updated_at = :now "
                            "WHERE invite_id = :id AND status = :pending"
                        ),
                        {"st": "ACCEPTED", "now": now, "id": row["invite_id"], "pending": "PENDING"},
                    )
                    store._audit(conn, actor_ref, "invite.accept", "acs_invite", _invite_ref(row["invite_id"]), "ok")
    except AcsError:
        raise
    except Exception as exc:  # tabela ausente/banco fora: fail-closed
        logger.warning("acs_invite gate_unavailable type=%s", type(exc).__name__)
        raise AcsError(503, "ACS_STORE_UNAVAILABLE") from exc
    with _GATE_LOCK:
        _GATE_CACHE[actor_ref] = now_mono + _GATE_TTL
    return None


# ------------------------------------------------------------------ catálogo de territórios (somente leitura)

_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def _label(value: Any) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        if value and len(value) <= 120 and not re.search(r"[\x00-\x1f]", value):
            return value
    return None


def _catalog_names() -> dict[str, Any]:
    """Nomes opcionais vindos de ACS_TERRITORY_CATALOG_JSON; entrada inválida é ignorada."""
    raw = territory_catalog_json()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("acs_territories catalog_json_invalid")
        return {}
    return data if isinstance(data, dict) else {}


def list_territories() -> dict[str, Any]:
    """Árvore município → UBS → microárea com IDs realmente usados no Core.

    Fontes: cadastro de pacientes (`enrollments`, só os IDs territoriais, sem nenhum dado
    do paciente), lotações ativas (`acs_assignments`) e o catálogo opcional de nomes.
    O nome é `null` quando não há rótulo; a tela mostra o ID nesse caso.
    """
    from sqlalchemy import text

    pairs: set[tuple[str, str, str | None]] = set()
    with store._engine().connect() as conn:
        for row in store._rows(conn.execute(text(
            "SELECT DISTINCT municipality_id, ubs_id, microarea_id FROM enrollments "
            "WHERE municipality_id IS NOT NULL AND ubs_id IS NOT NULL"
        ))):
            pairs.add((row["municipality_id"], row["ubs_id"], row.get("microarea_id")))
        for row in store._rows(conn.execute(text(
            "SELECT DISTINCT municipality_id, ubs_id, microarea_id FROM acs_assignments WHERE active = :active"
        ), {"active": True})):
            pairs.add((row["municipality_id"], row["ubs_id"], row["microarea_id"]))

    names = _catalog_names()
    tree: dict[str, dict[str, set[str]]] = {}

    def add(m: str, u: str | None, a: str | None) -> None:
        if not _ID_RE.match(str(m)):
            return
        units = tree.setdefault(m, {})
        if u is None or not _ID_RE.match(str(u)):
            return
        micro = units.setdefault(u, set())
        if a is not None and _ID_RE.match(str(a)):
            micro.add(a)

    for m, u, a in pairs:
        add(str(m), str(u), None if a is None else str(a))
    for m, entry in names.items():
        if not isinstance(entry, dict):
            continue
        add(str(m), None, None)
        for u, uentry in (entry.get("ubs") or {}).items() if isinstance(entry.get("ubs"), dict) else []:
            add(str(m), str(u), None)
            micros = uentry.get("microareas") if isinstance(uentry, dict) else None
            for a in (micros or {}) if isinstance(micros, dict) else []:
                add(str(m), str(u), str(a))

    def _dict(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    def name_of(m: str, u: str | None = None, a: str | None = None) -> str | None:
        entry = _dict(names.get(m))
        if u is None:
            return _label(entry.get("name"))
        unit = _dict(_dict(entry.get("ubs")).get(u))
        if a is None:
            return _label(unit.get("name"))
        micro = _dict(unit.get("microareas")).get(a)
        return _label(micro.get("name") if isinstance(micro, dict) else micro)

    municipalities = []
    for m in sorted(tree):
        units = []
        for u in sorted(tree[m]):
            units.append({
                "id": u,
                "name": name_of(m, u),
                "microareas": [{"id": a, "name": name_of(m, u, a)} for a in sorted(tree[m][u])],
            })
        municipalities.append({"id": m, "name": name_of(m), "ubs": units})
    return {"municipalities": municipalities}


def list_web_access(limit: int = 500) -> dict[str, Any]:
    """Base do acesso Web da enfermeira convidada: quem (subject Auth0), em qual território e em que situação.

    Só para a reconciliação do Identity (chave admin do servidor). Sem e-mail, nome ou dado de paciente.
    A situação é a efetiva: PENDING vencido sai como EXPIRED; REVOKED e EXPIRED viram "sem acesso" no Web.
    """
    from sqlalchemy import text

    with store._engine().connect() as conn:
        rows = store._rows(conn.execute(
            text(f"SELECT {_COLUMNS} FROM acs_invites ORDER BY created_at DESC, invite_id ASC LIMIT :limit"),
            {"limit": int(max(1, min(1000, limit)))},
        ))
    items = []
    for row in rows:
        subject = store._open(row.get("auth0_user_id"), "acs_invite.auth0_user_id")
        if not isinstance(subject, str) or not subject:
            continue
        items.append({
            "invite_id": row["invite_id"],
            "subject": subject,
            "status": _effective_status(row),
            "assignments": json.loads(row["territories"] or "[]"),
        })
    return {"items": items}
