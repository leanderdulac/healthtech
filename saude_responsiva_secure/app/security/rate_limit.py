"""Rate limiting com slowapi (Limiter + storage limits) e middleware por path."""

from __future__ import annotations

import ipaddress
import time
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.config import Settings, get_settings

LINK_CODE_REDEEM_PATH = "/api/v1/wearables/link-codes/redeem"


def parse_rate_limit_ip(value: Optional[str]) -> Optional[str]:
    """Aceita IPv4/IPv6; recusa lixo e cabeçalho forjado sem endereço válido."""
    text = (value or "").strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        if text.count(":") == 1:
            host, _, _port = text.partition(":")
            try:
                return str(ipaddress.ip_address(host))
            except ValueError:
                return None
        return None


def client_ip_for_request(request: Request, settings: Optional[Settings] = None) -> str:
    """IP do cliente para o resgate de código.

    Atrás do Cloud Run o peer imediato é o proxy. Com
    ``link_code_redeem_trust_forwarded_for``, usa o salto à direita de
    ``X-Forwarded-For`` (o endereço que o proxy confiável observou), não o
    primeiro valor — o cliente pode prefixar IPs falsos. Sem cabeçalho válido,
    cai no IP remoto.
    """
    settings = settings or get_settings()
    remote = "unknown"
    if request.client and request.client.host:
        remote = parse_rate_limit_ip(request.client.host) or request.client.host
    if not settings.link_code_redeem_trust_forwarded_for:
        return remote
    raw = request.headers.get("x-forwarded-for") or ""
    hops: List[str] = []
    for part in raw.split(","):
        parsed = parse_rate_limit_ip(part)
        if parsed:
            hops.append(parsed)
    if not hops:
        return remote
    trusted = settings.link_code_redeem_trusted_proxy_hops
    idx = len(hops) - trusted
    if idx < 0:
        idx = 0
    return hops[idx]


def _rate_limit_key(request: Request) -> str:
    """Identifica cliente por X-API-Key (preferido) ou IP remoto.

    Ingestão de wearables usa IP: centenas de apps compartilham a mesma
    INGEST_API_KEY e não podem cair no mesmo bucket global.
    O resgate de código de vínculo também usa IP, pelo mesmo motivo.
    """
    path = request.url.path
    if path.startswith("/api/v1/wearables/ingest") or path.startswith(
        "/api/v1/wearables/batch-ingest"
    ):
        return f"ip:{get_remote_address(request)}"
    if path.rstrip("/") == LINK_CODE_REDEEM_PATH:
        return f"ip:{client_ip_for_request(request)}"
    api_key = request.headers.get("X-API-Key")
    if api_key:
        return f"key:{api_key[:16]}"
    return get_remote_address(request)


# Limiter slowapi (exception handler / app.state.limiter)
limiter = Limiter(key_func=_rate_limit_key, default_limits=["120/minute"])


def _parse_limit(limit_str: str) -> Tuple[int, int]:
    """Retorna (max_requests, window_seconds)."""
    try:
        count_s, unit = limit_str.split("/", 1)
        max_requests = int(count_s)
        unit = unit.strip().lower()
        if "second" in unit:
            return max_requests, 1
        if "hour" in unit:
            return max_requests, 3600
        return max_requests, 60
    except Exception:
        return 120, 60


def _limit_for_path(path: str) -> str:
    settings = get_settings()
    if path.startswith("/api/v1/wearables/batch-ingest"):
        return settings.rate_limit_batch
    if path.startswith("/api/v1/wearables/ingest"):
        return settings.rate_limit_ingest
    if path.startswith("/api/v1/admin") or path.startswith("/api/reindex"):
        return settings.rate_limit_admin
    if path.rstrip("/") == LINK_CODE_REDEEM_PATH:
        return settings.rate_limit_link_code_redeem
    return settings.rate_limit_default


class SlidingWindowCounter:
    """Janela deslizante em memória (por processo)."""

    def __init__(self) -> None:
        self._hits: Dict[str, List[float]] = defaultdict(list)

    def hit(self, key: str, limit: int, window: int) -> Tuple[bool, int, int]:
        """
        Registra hit.
        Retorna (allowed, remaining, retry_after_seconds).
        """
        now = time.time()
        cutoff = now - window
        stamps = [t for t in self._hits[key] if t > cutoff]
        self._hits[key] = stamps
        if len(stamps) >= limit:
            oldest = stamps[0] if stamps else now
            retry = int(window - (now - oldest)) + 1
            return False, 0, max(1, retry)
        self._hits[key].append(now)
        remaining = limit - len(self._hits[key])
        return True, remaining, 0


_counter = SlidingWindowCounter()


class PathRateLimitMiddleware(BaseHTTPMiddleware):
    """
    Rate limit por path/chave usando janela deslizante.
    Expõe o Limiter do slowapi em app.state.limiter para o handler 429 padrão.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if (
            path in {"/api/health", "/health", "/favicon.ico"}
            or path.startswith("/docs")
            or path.startswith("/redoc")
            or path.startswith("/openapi")
            or path.startswith("/dashboard")
            or path == "/api/v1/ops/dashboard-bootstrap"
        ):
            return await call_next(request)

        limit_str = _limit_for_path(path)
        max_requests, window = _parse_limit(limit_str)
        key = f"{_rate_limit_key(request)}:{path}"
        allowed, remaining, retry_after = _counter.hit(key, max_requests, window)

        if not allowed:
            redeem = path.rstrip("/") == LINK_CODE_REDEEM_PATH
            return JSONResponse(
                status_code=429,
                content={
                    "detail": (
                        {
                            "error_code": "LINK_CODE_REDEEM_RATE_LIMITED",
                            "message": (
                                "Muitas tentativas de vínculo a partir deste endereço. "
                                "Aguarde e tente de novo."
                            ),
                        }
                        if redeem
                        else (
                            "Limite de requisições excedido. "
                            "Por favor, aguarde antes de tentar novamente."
                        )
                    ),
                    "error_code": (
                        "LINK_CODE_REDEEM_RATE_LIMITED" if redeem else "RATE_LIMIT_EXCEEDED"
                    ),
                    "retry_after_seconds": retry_after,
                },
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(max_requests),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(max_requests)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response
