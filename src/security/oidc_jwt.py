"""Verificação RS256 de JWT emitido pelo Auth0 (compartilhada por painel e ACS).

Sem dependência de biblioteca JWT: usa `cryptography`, que já está no
requirements. Valida assinatura (kid no JWKS, alg fixo RS256), `iss`, `aud`,
`exp`, `iat` e, opcionalmente, `azp`. Não registra o token nem claims em log.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

JwksProvider = Callable[[bool], Mapping[str, Any]]


class JwtVerificationError(Exception):
    """Token rejeitado. A mensagem é curta e não contém o token."""


def b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def split_jwt(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, str]:
    try:
        header_b64, payload_b64, sig_b64 = token.split(".")
        header = json.loads(b64url_decode(header_b64))
        claims = json.loads(b64url_decode(payload_b64))
        signature = b64url_decode(sig_b64)
    except (ValueError, json.JSONDecodeError) as exc:
        raise JwtVerificationError("token malformado") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise JwtVerificationError("token malformado")
    return header, claims, signature, f"{header_b64}.{payload_b64}"


def _find_rsa_key(keys_doc: Mapping[str, Any], kid: Any) -> Mapping[str, Any] | None:
    for key in keys_doc.get("keys", []) or []:
        if key.get("kid") == kid and key.get("kty") == "RSA":
            return key
    return None


def verify_rs256_jwt(
    token: str,
    *,
    issuer: str,
    audiences: Iterable[str],
    jwks_provider: JwksProvider,
    now: float | None = None,
    leeway: int = 60,
    expected_azp: str | None = None,
) -> dict[str, Any]:
    """Valida o JWT e devolve as claims. Levanta JwtVerificationError.

    `jwks_provider(force)` devolve o documento JWKS; `force=True` pede refresh
    (rotação de chave no Auth0). `audiences` precisa ter ao menos um valor.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    wanted_aud = {a for a in audiences if a}
    if not wanted_aud or not issuer:
        raise JwtVerificationError("verificador sem iss/aud configurado")
    if not isinstance(token, str) or token.count(".") != 2 or len(token) > 16384:
        raise JwtVerificationError("token malformado")
    header, claims, signature, signing_input = split_jwt(token)
    if header.get("alg") != "RS256":
        raise JwtVerificationError("alg não permitido")

    jwk = _find_rsa_key(jwks_provider(False), header.get("kid"))
    if jwk is None:
        jwk = _find_rsa_key(jwks_provider(True), header.get("kid"))
    if jwk is None:
        raise JwtVerificationError("kid desconhecido")
    try:
        public_key = rsa.RSAPublicNumbers(
            int.from_bytes(b64url_decode(jwk["e"]), "big"),
            int.from_bytes(b64url_decode(jwk["n"]), "big"),
        ).public_key()
        public_key.verify(signature, signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, KeyError, ValueError) as exc:
        raise JwtVerificationError("assinatura inválida") from exc

    current = now if now is not None else time.time()
    if claims.get("iss") != issuer:
        raise JwtVerificationError("iss inválido")
    aud = claims.get("aud")
    token_aud = set(aud) if isinstance(aud, list) else {aud}
    if not (token_aud & wanted_aud):
        raise JwtVerificationError("aud inválido")
    if expected_azp is not None and isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != expected_azp:
        raise JwtVerificationError("azp inválido")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp + leeway < current:
        raise JwtVerificationError("token expirado")
    iat = claims.get("iat")
    if isinstance(iat, (int, float)) and iat - leeway > current:
        raise JwtVerificationError("iat no futuro")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and nbf - leeway > current:
        raise JwtVerificationError("token ainda não válido")
    return claims
