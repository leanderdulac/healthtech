"""Normalização de telefone brasileiro para cadastro ACS e consentimento WhatsApp.

Aceita máscara, DDD com 0 à esquerda, prefixo 55/+55 e 10 ou 11 dígitos nacionais.
Número preenchido e irreconhecível não é descartado em silêncio: o chamador
recebe ValueError com mensagem em português.
"""

from __future__ import annotations

import re
from typing import Optional

PHONE_INVALID_MESSAGE = (
    "Telefone inválido. Informe DDD + número (10 ou 11 dígitos). "
    "Aceitamos 0 no DDD, prefixo 55 ou +55."
)

_PHONE_E164 = re.compile(r"^\+55[1-9]\d{9,10}$")
_FORMATTING = str.maketrans("", "", " ().-\t")


def digits_only(value: Optional[str]) -> str:
    return re.sub(r"\D", "", str(value or ""))


def national_br_digits(phone: Optional[str]) -> Optional[str]:
    """Devolve 10 ou 11 dígitos nacionais (DDD + número), ou None se irreconhecível."""
    raw = str(phone or "").strip()
    if not raw:
        return None
    digits = digits_only(raw)
    if not digits:
        return None
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("55") and len(digits) in (12, 13):
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) in (11, 12, 13):
        digits = digits[1:]
        if digits.startswith("55") and len(digits) in (12, 13):
            digits = digits[2:]
    if len(digits) not in (10, 11):
        return None
    if digits[0] == "0":
        return None
    ddd = int(digits[:2])
    if ddd < 11:
        return None
    return digits


def to_e164_br(phone: Optional[str]) -> Optional[str]:
    national = national_br_digits(phone)
    if not national:
        return None
    candidate = "+55" + national
    return candidate if _PHONE_E164.fullmatch(candidate) else None


def canonicalize_stored_phone(phone: Optional[str]) -> Optional[str]:
    """Normaliza para gravar no cadastro: dígitos nacionais, ou 55+nacional se veio assim.

    Vazio vira None. Preenchido e inválido levanta ValueError.
    """
    if phone is None:
        return None
    if isinstance(phone, str):
        cleaned = phone.strip().translate(_FORMATTING)
        if not cleaned:
            return None
        phone = cleaned
    national = national_br_digits(str(phone))
    if not national:
        raise ValueError(PHONE_INVALID_MESSAGE)
    original_digits = digits_only(str(phone))
    if original_digits.startswith("55") and len(original_digits) in (12, 13):
        return original_digits
    if original_digits.startswith("0" + "55") and len(original_digits) in (13, 14):
        return "55" + national
    return national


def phone_issue(phone: Optional[str]) -> Optional[str]:
    """None se vazio ou válido; 'invalid' se preenchido e irreconhecível."""
    raw = str(phone or "").strip()
    if not raw:
        return None
    return None if to_e164_br(raw) else "invalid"
