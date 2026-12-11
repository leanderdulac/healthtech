#!/usr/bin/env python3
"""Aplica a migração 015 (consultas/visitas confirmadas pela Central em ``wa_care_plan_items``), fora do boot.

Aditiva e idempotente (só ADD COLUMN IF NOT EXISTS). Exige a 008 aplicada. Recusa rodar sem
``CARE_APPOINTMENTS_MIGRATION_CONFIRM=yes``. Faça backup on-demand do Cloud SQL antes.

    CARE_APPOINTMENTS_MIGRATION_CONFIRM=yes DATABASE_URL="$DATABASE_URL" \\
    python scripts/apply_care_appointments_migration.py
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
    if os.getenv("CARE_APPOINTMENTS_MIGRATION_CONFIRM") != "yes":
        print("Recusado: defina CARE_APPOINTMENTS_MIGRATION_CONFIRM=yes. Nenhuma coluna foi criada.", file=sys.stderr)
        return 2
    from src.ops import central_store

    print(f"dialeto: {central_store.apply_appointment_schema(confirm=True)}")
    print(f"appointment_schema_ready: {central_store.appointment_schema_ready()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
