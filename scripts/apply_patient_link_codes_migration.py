#!/usr/bin/env python3
"""Aplica a migração 022 (códigos de vínculo relógio↔paciente), fora do boot.

Aditiva e idempotente (CREATE TABLE/INDEX IF NOT EXISTS). Recusa rodar sem
``PATIENT_LINK_CODES_MIGRATION_CONFIRM=yes``. Só rode com OK explícito do Leandro,
com backup antes.

    PATIENT_LINK_CODES_MIGRATION_CONFIRM=yes \\
    DATABASE_URL="$DATABASE_URL" \\
    python scripts/apply_patient_link_codes_migration.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECURE = ROOT / "saude_responsiva_secure"
MIGRATION = SECURE / "migrations" / "022_patient_link_codes.sql"
for path in (SECURE, ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def statements(sql: str) -> list[str]:
    lines = [ln.split("--", 1)[0] for ln in sql.splitlines()]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


def main(argv: list[str] | None = None) -> int:
    del argv
    if os.getenv("PATIENT_LINK_CODES_MIGRATION_CONFIRM") != "yes":
        print(
            "Recusado: defina PATIENT_LINK_CODES_MIGRATION_CONFIRM=yes. Nenhuma tabela foi criada.",
            file=sys.stderr,
        )
        return 2
    from app.services.durable_readings import database_url, redact_database_url
    from sqlalchemy import create_engine, text

    url = database_url()
    if not url:
        print("DATABASE_URL / OPERATIONAL_DATABASE_URL ausente. Nada feito.", file=sys.stderr)
        return 2
    print(f"Banco: {redact_database_url(url)}")
    engine = create_engine(url)
    with engine.begin() as conn:
        for stmt in statements(MIGRATION.read_text(encoding="utf-8")):
            conn.execute(text(stmt))
    print("Migração 022_patient_link_codes aplicada.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
