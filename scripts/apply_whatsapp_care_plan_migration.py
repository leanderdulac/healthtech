#!/usr/bin/env python3
"""Aplica a migração 008 (WhatsApp / plano de cuidado), fora do boot.

Aditiva e idempotente (só CREATE TABLE/INDEX IF NOT EXISTS). Recusa rodar sem
``WHATSAPP_CARE_PLAN_MIGRATION_CONFIRM=yes``. Só rode com OK explícito do Leandro.

    WHATSAPP_CARE_PLAN_MIGRATION_CONFIRM=yes \\
    DATABASE_URL="$DATABASE_URL" \\
    python scripts/apply_whatsapp_care_plan_migration.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECURE = ROOT / "saude_responsiva_secure"
for path in (SECURE, ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def main(argv: list[str] | None = None) -> int:
    del argv
    if os.getenv("WHATSAPP_CARE_PLAN_MIGRATION_CONFIRM") != "yes":
        print(
            "Recusado: defina WHATSAPP_CARE_PLAN_MIGRATION_CONFIRM=yes. Nenhuma tabela foi criada.",
            file=sys.stderr,
        )
        return 2

    from app.services import whatsapp_care
    from app.services.durable_readings import database_url, redact_database_url

    if not database_url():
        print("DATABASE_URL / OPERATIONAL_DATABASE_URL ausente. Nada feito.", file=sys.stderr)
        return 2
    print(f"Banco: {redact_database_url(database_url())}")
    dialect = whatsapp_care.apply_schema(confirm=True)
    print(f"Migração {whatsapp_care.MIGRATION_NAME} aplicada ({dialect}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
