"""Leitura do cadastro operacional no PostgreSQL (Cloud SQL).

Não substitui BigQuery. Sem DATABASE_URL, as rotas respondem 503.

Listagem autorizada (Next2U gate #30 / Core #6): a restrição de
autorização (allow-list e/ou escopos territoriais) entra no WHERE
**antes** de LIMIT/OFFSET. `total` é o COUNT do conjunto já filtrado,
nunca o COUNT(*) global de enrollments.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_engine = None

_WILDCARD_ALLOW = frozenset({"*", "ALL", "all"})
_SELECT_COLUMNS = (
    "patient_id, display_name, phone, caregiver_phone, programs, diseases, "
    "isolation_social, is_demo, municipality_id, ubs_id, microarea_id, created_at, updated_at"
)
_TERRITORY_DEFINED_SQL = (
    "municipality_id IS NOT NULL AND TRIM(municipality_id) <> '' "
    "AND ubs_id IS NOT NULL AND TRIM(ubs_id) <> ''"
)
_ORDER_SQL = "ORDER BY updated_at DESC, patient_id ASC"


class OperationalDbUnavailable(RuntimeError):
    """DATABASE_URL ausente ou Postgres inalcançável."""


class InvalidTerritoryScope(ValueError):
    """Token de território malformado (municipality_id vazio)."""


@dataclass(frozen=True)
class TerritoryScope:
    """Escopo territorial solicitado pelo BFF (não é identidade profissional).

    - `ubs_id` presente → escopo de UBS (`municipality_id` + `ubs_id`).
    - `ubs_id` ausente → escopo municipal (todas as UBS daquele município).
    - `microarea_id` presente (exige `ubs_id`) → só aquela microárea da UBS.
    """

    municipality_id: str
    ubs_id: Optional[str] = None
    microarea_id: Optional[str] = None

    def __post_init__(self) -> None:
        municipality = (self.municipality_id or "").strip()
        ubs = (self.ubs_id or "").strip() or None
        if not municipality:
            raise InvalidTerritoryScope("municipality_id vazio")
        object.__setattr__(self, "municipality_id", municipality)
        micro = (self.microarea_id or "").strip() or None
        if micro is not None and ubs is None:
            raise InvalidTerritoryScope("microarea_id exige ubs_id")
        object.__setattr__(self, "ubs_id", ubs)
        object.__setattr__(self, "microarea_id", micro)


def _database_url() -> str:
    return (os.getenv("DATABASE_URL") or os.getenv("OPERATIONAL_DATABASE_URL") or "").strip()


_LOCAL_DB_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_STRONG_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})


def ensure_database_sslmode(url: str) -> str:
    """Garante TLS na ida ao Postgres remoto.

    - ``sslmode=require`` entra na URL se não houver modo forte.
    - ``verify-ca`` e ``verify-full`` são mantidos.
    - ``disable``, ``allow`` e ``prefer`` em host remoto sobem para ``require``.
    - Socket Unix do Cloud SQL (``/cloudsql/``) e host local ficam como estão:
      o socket não fala TLS; o túnel do connector é que protege o trecho.
    """
    raw = (url or "").strip()
    if not raw.lower().startswith("postgres"):
        return raw
    if "/cloudsql/" in raw:
        return raw
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    socket_host = ""
    current_mode = ""
    for key, value in query_pairs:
        if key == "host" and not socket_host:
            socket_host = value
        if key == "sslmode":
            current_mode = (value or "").strip().lower()
    if socket_host.startswith("/"):
        return raw
    if host in _LOCAL_DB_HOSTS:
        return raw
    if current_mode in _STRONG_SSLMODES:
        return raw
    kept = [(key, value) for key, value in query_pairs if key != "sslmode"]
    kept.append(("sslmode", "require"))
    return urlunparse(parsed._replace(query=urlencode(kept)))


def _pool_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(lo, min(hi, value))


def get_engine():
    global _engine
    if _engine is not None:
        return _engine
    url = ensure_database_sslmode(_database_url())
    if not url:
        return None
    from sqlalchemy import create_engine

    connect_args: Dict[str, Any] = {}
    # A URL remota já sai de ensure_database_sslmode com sslmode forte.
    # connect_args só cobre o caso em que a URL ainda não declara o modo
    # (socket e localhost são isentos de propósito).
    if (
        url.startswith("postgresql")
        and "sslmode=" not in url.lower()
        and "/cloudsql/" not in url
        and "localhost" not in url
        and "127.0.0.1" not in url
    ):
        connect_args["sslmode"] = "require"
    # db-f1-micro do Cloud SQL aceita ~25 conexões no total. Dois serviços
    # Cloud Run (min 1) cabem com 2+2 cada; o teto evita estourar se o env
    # for definido alto demais. Ajuste fino: DB_POOL_SIZE / DB_MAX_OVERFLOW /
    # DB_POOL_TIMEOUT. Não abra um connect() por item da frota.
    _engine = create_engine(
        url,
        pool_pre_ping=True,
        pool_size=_pool_int("DB_POOL_SIZE", 2, 1, 8),
        max_overflow=_pool_int("DB_MAX_OVERFLOW", 2, 0, 8),
        pool_timeout=_pool_int("DB_POOL_TIMEOUT", 10, 1, 30),
        connect_args=connect_args,
    )
    return _engine


def set_engine(engine) -> None:
    """Injeta engine (testes). Sobrevive a DATABASE_URL ausente."""
    global _engine
    _engine = engine


def reset_engine() -> None:
    """Uso em testes."""
    global _engine
    if _engine is not None:
        try:
            _engine.dispose()
        except Exception:
            pass
    _engine = None


def parse_allowed_patient_ids(raw: Optional[str]) -> Tuple[Optional[frozenset[str]], bool]:
    """Interpreta ALLOWED_PATIENT_IDS.

    Retorna `(ids, is_wildcard)`:
    - wildcard (`*` / `ALL`) → `(None, True)` — sem restrição por ID
    - lista finita → `(frozenset, False)`
    - ausente/vazio → `(frozenset(), False)` — fail-closed (nenhum ID)
    """
    text = (raw or "").strip()
    if not text:
        return frozenset(), False
    tokens = {p.strip() for p in text.split(",") if p.strip()}
    if tokens & _WILDCARD_ALLOW:
        return None, True
    return frozenset(tokens), False


def parse_territory_scopes(
    territory: Optional[Sequence[str]] = None,
    municipality_id: Optional[Sequence[str]] = None,
    ubs_id: Optional[Sequence[str]] = None,
    microarea_id: Optional[Sequence[str]] = None,
) -> List[TerritoryScope]:
    """Converte query params em escopos territoriais (união, sem duplicata)."""
    scopes: List[TerritoryScope] = []
    seen: set[Tuple[str, Optional[str], Optional[str]]] = set()

    def _add(scope: TerritoryScope) -> None:
        key = (scope.municipality_id, scope.ubs_id, scope.microarea_id)
        if key not in seen:
            seen.add(key)
            scopes.append(scope)

    for token in territory or ():
        raw = (token or "").strip()
        if not raw:
            continue
        if ":" in raw:
            mun, _, ubs = raw.partition(":")
            _add(TerritoryScope(mun, ubs))
        else:
            _add(TerritoryScope(raw, None))

    mun_list = [(m or "").strip() for m in (municipality_id or ()) if (m or "").strip()]
    ubs_list = [(u or "").strip() for u in (ubs_id or ())]
    if len(ubs_list) > len(mun_list):
        raise InvalidTerritoryScope(
            "ubs_id sem municipality_id correspondente (parear por índice)"
        )
    micro_list = [(m or "").strip() for m in (microarea_id or ())]
    if len(micro_list) > len(ubs_list):
        raise InvalidTerritoryScope(
            "microarea_id sem ubs_id correspondente (parear por índice)"
        )
    for idx, mun in enumerate(mun_list):
        ubs = ubs_list[idx] if idx < len(ubs_list) else ""
        micro = micro_list[idx] if idx < len(micro_list) else ""
        _add(TerritoryScope(mun, ubs or None, micro or None))
    return scopes


def has_authorized_constraint(
    allowed_patient_ids: Optional[AbstractSet[str]],
    territories: Optional[Sequence[TerritoryScope]],
) -> bool:
    """True se há restrição server-side (allow-list finita e/ou território)."""
    if territories:
        return True
    return allowed_patient_ids is not None and len(allowed_patient_ids) > 0


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
        return [value] if value else []
    try:
        return list(value)
    except TypeError:
        return []


def _open_enrollment_scalar(value: Any, field: str) -> Any:
    """Abre um enc1:. Texto legado volta igual. Sem chave, falha fechado."""
    if not isinstance(value, str) or not value.startswith("enc1:"):
        return value
    try:
        from app.security.field_crypto import FieldCryptoError, open_text
    except Exception as exc:
        raise OperationalDbUnavailable(
            "Cadastro cifrado, mas o módulo de criptografia não está disponível"
        ) from exc
    try:
        return open_text(value, aad=field)
    except FieldCryptoError as exc:
        raise OperationalDbUnavailable(
            "Falha ao abrir campo cifrado do cadastro"
        ) from exc


def _open_enrollment_field(value: Any, field: str) -> Any:
    """Abre escalar ou cada elemento de um text[] (doenças).

    Elemento em claro no meio de elementos enc1: continua legível.
    """
    if isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes)):
        return [_open_enrollment_scalar(item, field) for item in value]
    return _open_enrollment_scalar(value, field)


def _row_to_patient(row: Any) -> Dict[str, Any]:
    mapping = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)
    created = mapping.get("created_at")
    updated = mapping.get("updated_at")
    return {
        "patient_id": mapping.get("patient_id"),
        "display_name": _open_enrollment_field(
            mapping.get("display_name"), "enrollment.display_name"
        ),
        "phone": _open_enrollment_field(mapping.get("phone"), "enrollment.phone"),
        "caregiver_phone": _open_enrollment_field(
            mapping.get("caregiver_phone"), "enrollment.caregiver_phone"
        ),
        "programs": _as_list(mapping.get("programs")),
        "diseases": _as_list(
            _open_enrollment_field(mapping.get("diseases"), "enrollment.diseases")
        ),
        "isolation_social": bool(mapping.get("isolation_social")),
        "is_demo": bool(mapping.get("is_demo")),
        "municipality_id": mapping.get("municipality_id"),
        "ubs_id": mapping.get("ubs_id"),
        "microarea_id": mapping.get("microarea_id"),
        "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
        "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else updated,
    }


def _build_authorized_where(
    *,
    allowed_patient_ids: Optional[AbstractSet[str]],
    territories: Sequence[TerritoryScope],
    require_defined_territory: bool,
) -> Tuple[str, Dict[str, Any], List[str]]:
    """Monta WHERE parametrizado. Nunca interpola valores do cliente no SQL."""
    clauses: List[str] = []
    params: Dict[str, Any] = {}
    expanding: List[str] = []

    if require_defined_territory:
        clauses.append(f"({_TERRITORY_DEFINED_SQL})")

    if allowed_patient_ids is not None:
        clauses.append("patient_id IN :allowed_ids")
        params["allowed_ids"] = list(allowed_patient_ids)
        expanding.append("allowed_ids")

    if territories:
        territory_parts: List[str] = []
        for idx, scope in enumerate(territories):
            mun_key = f"territory_mun_{idx}"
            params[mun_key] = scope.municipality_id
            if scope.ubs_id is None:
                territory_parts.append(f"municipality_id = :{mun_key}")
            else:
                ubs_key = f"territory_ubs_{idx}"
                params[ubs_key] = scope.ubs_id
                if scope.microarea_id is None:
                    territory_parts.append(
                        f"(municipality_id = :{mun_key} AND ubs_id = :{ubs_key})"
                    )
                else:
                    micro_key = f"territory_micro_{idx}"
                    params[micro_key] = scope.microarea_id
                    territory_parts.append(
                        f"(municipality_id = :{mun_key} AND ubs_id = :{ubs_key} "
                        f"AND microarea_id = :{micro_key})"
                    )
        clauses.append("(" + " OR ".join(territory_parts) + ")")

    if not clauses:
        return "", params, expanding
    return " WHERE " + " AND ".join(clauses), params, expanding


def _execute(sql: str, params: Dict[str, Any], expanding: Iterable[str]):
    from sqlalchemy import bindparam, text

    stmt = text(sql)
    expanding_names = list(expanding)
    if expanding_names:
        stmt = stmt.bindparams(
            *(bindparam(name, expanding=True) for name in expanding_names)
        )
    engine = get_engine()
    if engine is None:
        raise OperationalDbUnavailable("DATABASE_URL não configurada")
    with engine.connect() as conn:
        return conn.execute(stmt, params)


def list_patients(
    limit: int = 50,
    offset: int = 0,
    *,
    allowed_patient_ids: Optional[AbstractSet[str]] = None,
    territories: Optional[Sequence[TerritoryScope]] = None,
    require_defined_territory: bool = False,
    fail_closed_without_constraint: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    """Lista enrollments.

    Quando `fail_closed_without_constraint` é True e não há allow-list finita
    nem território, devolve `([], 0)` sem COUNT(*) global.

    Allow-list vazia (`frozenset()`) também é fail-closed.
    `allowed_patient_ids is None` significa “sem filtro de ID”.
    """
    scopes = list(territories or ())
    if allowed_patient_ids is not None and len(allowed_patient_ids) == 0:
        return [], 0
    if fail_closed_without_constraint and not has_authorized_constraint(
        allowed_patient_ids, scopes
    ):
        return [], 0

    engine = get_engine()
    if engine is None:
        raise OperationalDbUnavailable("DATABASE_URL não configurada")

    where_sql, params, expanding = _build_authorized_where(
        allowed_patient_ids=allowed_patient_ids,
        territories=scopes,
        require_defined_territory=require_defined_territory,
    )
    page_params = dict(params)
    page_params["limit"] = int(limit)
    page_params["offset"] = int(offset)

    count_sql = f"SELECT COUNT(*) AS n FROM enrollments{where_sql}"
    list_sql = (
        f"SELECT {_SELECT_COLUMNS} FROM enrollments{where_sql} "
        f"{_ORDER_SQL} LIMIT :limit OFFSET :offset"
    )

    try:
        total = int(_execute(count_sql, params, expanding).scalar_one())
        rows = _execute(list_sql, page_params, expanding).fetchall()
        return [_row_to_patient(r) for r in rows], total
    except OperationalDbUnavailable:
        raise
    except Exception as exc:
        logger.warning("Falha ao listar pacientes operacionais: %s", exc)
        raise OperationalDbUnavailable(str(exc)) from exc


_GET_SQL = f"""
SELECT {_SELECT_COLUMNS}
FROM enrollments
WHERE patient_id = :patient_id
"""

# Migração 018 (Onda 1): nome do cuidador e medicamentos do cadastro do ACS, cifrados.
_CARE_COLUMNS = ("caregiver_name", "medications")
_GET_SQL_WITH_CARE = f"""
SELECT {_SELECT_COLUMNS}, {", ".join(_CARE_COLUMNS)}
FROM enrollments
WHERE patient_id = :patient_id
"""
_GET_SQL_WITH_CARE_OPT_IN = f"""
SELECT {_SELECT_COLUMNS}, {", ".join(_CARE_COLUMNS)}, whatsapp_reminders_opt_in
FROM enrollments
WHERE patient_id = :patient_id
"""
_ENROLLMENT_HAS_OPT_IN: Dict[str, bool] = {}
_ENROLLMENT_HAS_CARE: Dict[str, bool] = {}


def _enrollments_have_care(conn) -> bool:
    """True quando enrollments já tem as colunas da migração 018 (cache por engine)."""
    from sqlalchemy import inspect

    key = str(conn.engine.url)
    if key not in _ENROLLMENT_HAS_CARE:
        try:
            cols = {c["name"] for c in inspect(conn).get_columns("enrollments")}
        except Exception:  # noqa: BLE001
            return False
        _ENROLLMENT_HAS_CARE[key] = all(c in cols for c in _CARE_COLUMNS)
    return _ENROLLMENT_HAS_CARE[key]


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


def _open_opt_in(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    raw = _open_enrollment_scalar(value, "enrollment.whatsapp_reminders_opt_in")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    role = parsed.get("recipient_role")
    return {
        "granted": bool(parsed.get("granted")),
        "recipient_role": role if role in {"PATIENT", "CAREGIVER", "BOTH"} else None,
        "evidence": parsed.get("evidence"),
    }


def _open_medications(value: Any) -> list[dict[str, str]] | None:
    """Abre o JSON cifrado de medications; NULL (nunca informado) continua None."""
    if value is None:
        return None
    raw = _open_enrollment_scalar(value, "enrollment.medications")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list):
        return None
    from src.acs.medication_schedule import public_medication

    return [public_medication(item) for item in parsed if isinstance(item, dict)]


def purge_patient(patient_id: str) -> int:
    """Apaga a linha de enrollments deste paciente. Sem banco, não faz nada."""
    wanted = (patient_id or "").strip()
    if not wanted:
        return 0
    engine = get_engine()
    if engine is None:
        return 0
    from sqlalchemy import text

    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM enrollments WHERE patient_id = :patient_id"),
                {"patient_id": wanted},
            )
        return int(result.rowcount or 0)
    except Exception as exc:
        logger.warning("Falha ao apagar cadastro operacional: %s", exc)
        return 0


def get_patient(patient_id: str) -> Optional[Dict[str, Any]]:
    engine = get_engine()
    if engine is None:
        raise OperationalDbUnavailable("DATABASE_URL não configurada")
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            with_care = _enrollments_have_care(conn)
            with_opt = with_care and _enrollments_have_opt_in(conn)
            sql = _GET_SQL_WITH_CARE_OPT_IN if with_opt else (_GET_SQL_WITH_CARE if with_care else _GET_SQL)
            row = conn.execute(
                text(sql), {"patient_id": patient_id}
            ).fetchone()
        if not row:
            return None
        patient = _row_to_patient(row)
        mapping = dict(row._mapping)
        if with_care:
            patient["caregiver_name"] = _open_enrollment_field(
                mapping.get("caregiver_name"), "enrollment.caregiver_name"
            )
            patient["medications"] = _open_medications(mapping.get("medications"))
        if with_opt:
            patient["whatsapp_reminders_opt_in"] = _open_opt_in(mapping.get("whatsapp_reminders_opt_in"))
        patient["risk_assessment"] = _latest_risk_assessment(engine, patient_id)
        return patient
    except OperationalDbUnavailable:
        raise
    except Exception as exc:
        logger.warning("Falha ao buscar paciente operacional %s: %s", patient_id, exc)
        raise OperationalDbUnavailable(str(exc)) from exc


def _latest_risk_assessment(engine, patient_id: str) -> Optional[Dict[str, Any]]:
    """Última avaliação oficial de risco (migração 019), decifrada. None se não houver ou sem a tabela."""
    from sqlalchemy import inspect, text

    try:
        with engine.connect() as conn:
            if not inspect(conn).has_table("acs_patient_risk_assessments"):
                return None
            row = conn.execute(
                text(
                    "SELECT assessment_id, assessment FROM acs_patient_risk_assessments WHERE patient_id = :pid "
                    "ORDER BY evaluated_at DESC, registry_version DESC LIMIT 1"
                ),
                {"pid": patient_id},
            ).fetchone()
    except OperationalDbUnavailable:
        raise
    except Exception as exc:
        logger.warning("Falha ao ler avaliação de risco: %s", type(exc).__name__)
        raise OperationalDbUnavailable("risk assessment unavailable") from exc
    if row is None:
        return None
    raw = _open_enrollment_scalar(row[1], f"acs_patient_risk.assessment:{row[0]}")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None
