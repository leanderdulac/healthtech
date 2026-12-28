"""Estado durável do conector (dedup entre execuções e correlação de webhooks)."""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
_LOCK_ID = 7_470_221_301  # pg_advisory_lock do executor (uma execução por vez)

# Estados locais do envio
SENDING = "SENDING"          # gravado ANTES de chamar o SM Click; se ficar assim, é incerto
ACCEPTED = "ACCEPTED"        # SM Click respondeu status=true; aguardando evento de envio
BOUND = "BOUND"              # evento de envio correlacionado; SENT postado ao Core
REJECTED = "REJECTED"        # recusa explícita; FAILED postado
UNCERTAIN = "UNCERTAIN"      # timeout/5xx/resposta estranha; nunca reenviar
BLOCKED = "BLOCKED"          # conector decidiu não enviar (allowlist, modelo, lease...)
DEFERRED = "DEFERRED"        # mesmo telefone ainda na janela; nova tentativa depois
OPEN_STATES = (SENDING, ACCEPTED)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _split_sql(sql: str) -> List[str]:
    lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


class Store:
    def __init__(self, engine: Engine):
        self.engine = engine
        self.dialect = engine.dialect.name

    @classmethod
    def from_url(cls, url: str) -> "Store":
        if not url:
            raise ValueError("banco do conector não configurado")
        kw = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            kw = {"connect_args": {"check_same_thread": False}}
        return cls(create_engine(url, **kw))

    # ------------------------------------------------------------------ schema
    def apply_schema(self, *, confirm: bool = False) -> None:
        if self.dialect != "sqlite" and not confirm:
            raise RuntimeError("Schema do conector só com confirmação explícita (cli migrate --confirm).")
        with self.engine.begin() as conn:
            for stmt in _split_sql(SCHEMA_PATH.read_text(encoding="utf-8")):
                conn.execute(text(stmt))

    def schema_ready(self) -> bool:
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1 FROM smc_conn_events WHERE 1=0"))
            return True
        except Exception:
            return False

    @contextlib.contextmanager
    def run_lock(self) -> Iterator[bool]:
        """Garante uma execução por vez (Postgres). SQLite (testes): sempre True."""
        if self.dialect != "postgresql":
            yield True
            return
        with self.engine.connect() as conn:
            got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LOCK_ID}).scalar())
            try:
                yield got
            finally:
                if got:
                    conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_ID})
                    conn.commit()

    # ------------------------------------------------------------------ envios
    def get_dispatch(self, dispatch_id: str) -> Optional[Dict[str, Any]]:
        with self.engine.connect() as conn:
            row = conn.execute(text("SELECT * FROM smc_conn_dispatches WHERE dispatch_id=:d"), {"d": dispatch_id}).mappings().first()
        return dict(row) if row else None

    def known(self, dispatch_id: str, idempotency_key: str) -> bool:
        with self.engine.connect() as conn:
            row = conn.execute(
                text("SELECT state FROM smc_conn_dispatches WHERE dispatch_id=:d OR idempotency_key=:k"),
                {"d": dispatch_id, "k": idempotency_key},
            ).first()
        if row is None:
            return False
        # DEFERRED pode voltar na próxima janela; os demais estados não reenviam.
        return str(row[0]) != DEFERRED

    def reserve(self, *, dispatch_id: str, idempotency_key: str, consent_id: str, message_kind: str,
                template_name: str, phone_hash: str, reply_map: Dict[str, str], lease_until: Optional[str],
                state: str = SENDING, error_code: Optional[str] = None) -> bool:
        """Grava o envio ANTES do provedor. False = já existia (não enviar de novo)."""
        now = iso(utcnow())
        try:
            with self.engine.begin() as conn:
                existing = conn.execute(
                    text("SELECT state FROM smc_conn_dispatches WHERE dispatch_id=:d OR idempotency_key=:k"),
                    {"d": dispatch_id, "k": idempotency_key},
                ).first()
                if existing and str(existing[0]) == DEFERRED:
                    conn.execute(
                        text(
                            "UPDATE smc_conn_dispatches SET state=:st, error_code=:err, consent_id=:c, "
                            "message_kind=:mk, template_name=:t, phone_hash=:ph, reply_map=:rm, "
                            "lease_until=:lu, updated_at=:now WHERE dispatch_id=:d"
                        ),
                        {"d": dispatch_id, "c": consent_id, "mk": message_kind, "t": template_name,
                         "ph": phone_hash, "st": state, "err": error_code,
                         "rm": json.dumps(reply_map, ensure_ascii=False), "lu": lease_until, "now": now},
                    )
                    return True
                if existing:
                    return False
                conn.execute(
                    text(
                        "INSERT INTO smc_conn_dispatches (dispatch_id, idempotency_key, consent_id, message_kind, "
                        "template_name, phone_hash, state, error_code, reply_map, lease_until, created_at, updated_at) "
                        "VALUES (:d, :k, :c, :mk, :t, :ph, :st, :err, :rm, :lu, :now, :now)"
                    ),
                    {"d": dispatch_id, "k": idempotency_key, "c": consent_id, "mk": message_kind, "t": template_name,
                     "ph": phone_hash, "st": state, "err": error_code, "rm": json.dumps(reply_map, ensure_ascii=False),
                     "lu": lease_until, "now": now},
                )
            return True
        except IntegrityError:
            return False

    def set_state(self, dispatch_id: str, state: str, *, error_code: Optional[str] = None,
                  accepted: bool = False) -> None:
        now = iso(utcnow())
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE smc_conn_dispatches SET state=:st, error_code=COALESCE(:err, error_code), "
                    "accepted_at=CASE WHEN :acc THEN :now ELSE accepted_at END, updated_at=:now WHERE dispatch_id=:d"
                ),
                {"st": state, "err": error_code, "acc": accepted, "now": now, "d": dispatch_id},
            )

    def has_unbound_for_phone(self, phone_hash: str, since: datetime) -> bool:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT created_at FROM smc_conn_dispatches WHERE phone_hash=:ph AND state IN ('SENDING','ACCEPTED')"),
                {"ph": phone_hash},
            ).all()
        return any(parse_ts(r[0]) >= since for r in rows)

    def bind_candidates(self, phone_hash: str, since: datetime) -> List[Dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT * FROM smc_conn_dispatches WHERE phone_hash=:ph AND state='ACCEPTED' AND provider_message_id IS NULL"),
                {"ph": phone_hash},
            ).mappings().all()
        return [dict(r) for r in rows if parse_ts(r["accepted_at"] or r["created_at"]) >= since]

    def bind(self, dispatch_id: str, *, message_id: str, whatsapp_id: Optional[str]) -> bool:
        now = iso(utcnow())
        with self.engine.begin() as conn:
            res = conn.execute(
                text(
                    "UPDATE smc_conn_dispatches SET state='BOUND', provider_message_id=:m, provider_whatsapp_id=:w, "
                    "bound_at=:now, updated_at=:now WHERE dispatch_id=:d AND state='ACCEPTED' AND provider_message_id IS NULL"
                ),
                {"m": message_id, "w": whatsapp_id, "now": now, "d": dispatch_id},
            )
        return (res.rowcount or 0) == 1

    def by_provider_ref(self, refs: List[str]) -> List[Dict[str, Any]]:
        refs = [r for r in refs if r]
        if not refs:
            return []
        out: Dict[str, Dict[str, Any]] = {}
        with self.engine.connect() as conn:
            for ref in refs:
                for r in conn.execute(
                    text("SELECT * FROM smc_conn_dispatches WHERE provider_message_id=:r OR provider_whatsapp_id=:r"),
                    {"r": ref},
                ).mappings().all():
                    out[r["dispatch_id"]] = dict(r)
        return list(out.values())

    def bound_for_phone(self, phone_hash: str, since: datetime) -> List[Dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT * FROM smc_conn_dispatches WHERE phone_hash=:ph AND state='BOUND'"), {"ph": phone_hash}
            ).mappings().all()
        return sorted((dict(r) for r in rows if parse_ts(r["bound_at"]) >= since), key=lambda r: r["bound_at"])

    # ------------------------------------------------------------------ eventos
    def record_event(self, *, event_key: str, event_name: str, outcome: str, dispatch_id: Optional[str] = None,
                     forward_kind: Optional[str] = None, forward_payload: Optional[Dict[str, Any]] = None) -> bool:
        """False = evento repetido (idempotência)."""
        now = iso(utcnow())
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO smc_conn_events (event_key, event_name, dispatch_id, outcome, forward_kind, "
                        "forward_payload, attempts, reply_sent, created_at, updated_at) VALUES "
                        "(:k, :n, :d, :o, :fk, :fp, 0, :rs, :now, :now)"
                    ),
                    {"k": event_key, "n": event_name, "d": dispatch_id, "o": outcome, "fk": forward_kind,
                     "fp": json.dumps(forward_payload) if forward_payload else None, "rs": False, "now": now},
                )
            return True
        except IntegrityError:
            return False

    def update_event(self, event_key: str, *, outcome: str, error: Optional[str] = None,
                     reply_sent: Optional[bool] = None) -> None:
        now = iso(utcnow())
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE smc_conn_events SET outcome=:o, attempts=attempts+1, last_error=:e, "
                    "reply_sent=COALESCE(:rs, reply_sent), updated_at=:now WHERE event_key=:k"
                ),
                {"o": outcome, "e": (error or "")[:200] or None, "rs": reply_sent, "now": now, "k": event_key},
            )

    def pending_events(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT * FROM smc_conn_events WHERE outcome='PENDING' ORDER BY created_at LIMIT :l"), {"l": limit}
            ).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d["forward_payload"] = json.loads(d["forward_payload"]) if d.get("forward_payload") else None
            out.append(d)
        return out

    def counts(self) -> Dict[str, Dict[str, int]]:
        with self.engine.connect() as conn:
            d = {r[0]: int(r[1]) for r in conn.execute(text("SELECT state, COUNT(*) FROM smc_conn_dispatches GROUP BY state"))}
            e = {r[0]: int(r[1]) for r in conn.execute(text("SELECT outcome, COUNT(*) FROM smc_conn_events GROUP BY outcome"))}
        return {"dispatches": d, "events": e}

    # ------------------------------------------------------------------ retenção
    def purge(self, *, days: int, apply: bool = False, now: Optional[datetime] = None) -> Dict[str, int]:
        cutoff = iso((now or utcnow()) - timedelta(days=days))
        with self.engine.begin() as conn:
            d = [
                r[0] for r in conn.execute(text("SELECT dispatch_id, updated_at, state FROM smc_conn_dispatches")).all()
                if r[2] not in OPEN_STATES and iso(parse_ts(r[1])) < cutoff
            ]
            e = [r[0] for r in conn.execute(text("SELECT event_key, updated_at, outcome FROM smc_conn_events")).all()
                 if r[2] != "PENDING" and iso(parse_ts(r[1])) < cutoff]
            if apply:
                for k in e:
                    conn.execute(text("DELETE FROM smc_conn_events WHERE event_key=:k"), {"k": k})
                for k in d:
                    conn.execute(text("DELETE FROM smc_conn_dispatches WHERE dispatch_id=:k"), {"k": k})
        return {"dispatches": len(d), "events": len(e), "applied": apply}
