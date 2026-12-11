"""Cliente HTTP do Core (rotas /api/v1/whatsapp-care). Nunca loga corpo."""

from __future__ import annotations

from typing import Any, Dict, Optional

import httpx


class CoreUnavailable(RuntimeError):
    pass


class CoreGateClosed(RuntimeError):
    """503 do Core: canal desligado/flags. Parar e verificar; nunca forçar."""


class CoreRejected(RuntimeError):
    def __init__(self, status: int):
        super().__init__(f"http_{status}")
        self.status = status


class CoreClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 15.0,
                 transport: Optional[httpx.BaseTransport] = None):
        if not base_url.startswith("https://") and not base_url.startswith("http://testserver"):
            raise ValueError("Core precisa ser https")
        self._c = httpx.Client(base_url=base_url.rstrip("/") + "/api/v1/whatsapp-care",
                               headers={"X-API-Key": api_key}, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._c.close()

    def _req(self, method: str, path: str, **kw) -> Dict[str, Any]:
        try:
            r = self._c.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise CoreUnavailable(type(exc).__name__) from None
        if r.status_code == 503:
            raise CoreGateClosed("core_503")
        if r.status_code >= 500:
            raise CoreUnavailable(f"http_{r.status_code}")
        if r.status_code >= 400:
            raise CoreRejected(r.status_code)
        return r.json()

    def due(self, *, limit: int, claim: bool) -> Dict[str, Any]:
        return self._req("GET", "/due", params={"limit": limit, "claim": "true" if claim else "false"})

    def due_scoped(self, *, limit: int, claim: bool, patient_ids: list[str]) -> Dict[str, Any]:
        return self._req(
            "POST", "/due/scoped", json={"limit": limit, "claim": claim, "patient_ids": patient_ids}
        )

    def post_status(self, dispatch_id: str, *, status: str, provider_event_id: str,
                    occurred_at: Optional[str] = None, provider_message_id: Optional[str] = None,
                    error_code: Optional[str] = None) -> Dict[str, Any]:
        body = {"status": status, "provider_event_id": provider_event_id}
        if occurred_at:
            body["occurred_at"] = occurred_at
        if provider_message_id:
            body["provider_message_id"] = provider_message_id[:128]
        if error_code:
            body["error_code"] = error_code[:64]
        return self._req("POST", f"/dispatches/{dispatch_id}/status", json=body)

    def post_report(self, *, dispatch_id: str, provider_event_id: str, report_code: Optional[str] = None,
                    keyword: Optional[str] = None, occurred_at: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"dispatch_id": dispatch_id, "provider_event_id": provider_event_id}
        if report_code:
            body["report_code"] = report_code
        if keyword:
            body["keyword"] = keyword
        if occurred_at:
            body["occurred_at"] = occurred_at
        return self._req("POST", "/reports", json=body)
