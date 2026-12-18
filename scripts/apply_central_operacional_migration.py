#!/usr/bin/env python3
"""Aplica as migrações 010 (Central Operacional: alertas, transições, trilha), 012 (ocorrências da matriz), 014
(detalhes das ações da Web: correlação + nota cifrada) e 017 (trilha de override humano), fora do boot.

Aditiva e idempotente (só CREATE TABLE/INDEX IF NOT EXISTS). Recusa rodar sem
``CENTRAL_OPS_MIGRATION_CONFIRM=yes``. Faça backup on-demand do Cloud SQL antes.

    CENTRAL_OPS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \\
    python scripts/apply_central_operacional_migration.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "saude_responsiva_secure", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def main() -> int:
    if os.getenv("CENTRAL_OPS_MIGRATION_CONFIRM") != "yes":
        print("Recusado: defina CENTRAL_OPS_MIGRATION_CONFIRM=yes. Nenhuma tabela foi criada.", file=sys.stderr)
        return 2
    from src.ops import central_store

    print(f"dialeto: {central_store.apply_schema(confirm=True)}")
    print(f"schema_ready: {central_store.schema_ready()}")
    print(f"matrix_schema_ready: {central_store.matrix_schema_ready()}")
    print(f"details_schema_ready: {central_store.details_schema_ready()}")
    print(f"overrides_schema_ready: {central_store.overrides_schema_ready()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
