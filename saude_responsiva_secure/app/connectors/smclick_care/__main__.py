"""CLI do conector.

    python -m app.connectors.smclick_care run            # uma execução (Cloud Run Job)
    python -m app.connectors.smclick_care check          # preflight sem chamar /due
    python -m app.connectors.smclick_care migrate --confirm
    python -m app.connectors.smclick_care purge [--apply]
    python -m app.connectors.smclick_care serve          # receptor de webhook (uvicorn)

Saída: só contagens e motivos; nunca chaves, telefones ou conteúdo.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys

from .config import ConnectorSettings


def _clients(settings: ConnectorSettings):
    from .core_client import CoreClient
    from .smclick_api import SmClickApi
    from .store import Store

    core = CoreClient(settings.core_base_url, settings.core_api_key, timeout=settings.http_timeout_seconds)
    smc = SmClickApi(settings.smclick_base_url, settings.smclick_api_token, settings.smclick_instance_id,
                     timeout=settings.http_timeout_seconds)
    store = Store.from_url(settings.database_url) if settings.database_url else None
    return core, smc, store


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="smclick_care")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check")
    m = sub.add_parser("migrate")
    m.add_argument("--confirm", action="store_true")
    pg = sub.add_parser("purge")
    pg.add_argument("--apply", action="store_true")
    sub.add_parser("serve")
    args = p.parse_args(argv)
    settings = ConnectorSettings.from_env()

    if args.cmd == "serve":
        import uvicorn

        from .webhook import create_app

        uvicorn.run(create_app(settings), host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
        return 0

    if args.cmd == "migrate":
        from .store import Store

        Store.from_url(settings.database_url).apply_schema(confirm=args.confirm)
        print(json.dumps({"schema": "ok"}))
        return 0

    if args.cmd == "purge":
        from .store import Store

        print(json.dumps(Store.from_url(settings.database_url).purge(days=settings.retention_days, apply=args.apply)))
        return 0

    if not settings.enabled:
        print(json.dumps({"ran": False, "reason": "SMCLICK_CONNECTOR_ENABLED=false"}))
        return 0

    core, smc, store = _clients(settings)
    if args.cmd == "check":
        from .executor import EXPECTED_TEMPLATES, approved_templates

        approved = approved_templates(smc)
        out = {
            "problems_for_send": settings.problems_for_send(),
            "templates_missing": [n for n in EXPECTED_TEMPLATES if n not in approved],
            "store_ready": bool(store and store.schema_ready()),
            "store_counts": store.counts() if store and store.schema_ready() else None,
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0

    from .executor import run_once

    result = run_once(settings, core=core, smc=smc, store=store)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
