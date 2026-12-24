"""Normalização de telefone brasileiro para cadastro e consentimento WhatsApp."""

from src.acs.phone import canonicalize_stored_phone, national_br_digits, to_e164_br
import pytest


def test_national_and_e164_forms():
    assert to_e164_br("31988881032") == "+5531988881032"
    assert to_e164_br("(31) 98888-1032") == "+5531988881032"
    assert to_e164_br("031988881032") == "+5531988881032"
    assert to_e164_br("5531988881032") == "+5531988881032"
    assert to_e164_br("+5531988881032") == "+5531988881032"
    assert to_e164_br("3133331032") == "+553133331032"
    assert national_br_digits("031988881032") == "31988881032"


def test_canonicalize_keeps_legacy_55_prefix_and_strips_trunk_zero():
    assert canonicalize_stored_phone("5531999990000") == "5531999990000"
    assert canonicalize_stored_phone("(31) 98888-1032") == "31988881032"
    assert canonicalize_stored_phone("031988881032") == "31988881032"
    assert canonicalize_stored_phone("") is None
    assert canonicalize_stored_phone(None) is None


def test_invalid_phone_raises_portuguese_message():
    with pytest.raises(ValueError, match="Telefone inválido"):
        canonicalize_stored_phone("219888810321")
    assert to_e164_br("219888810321") is None
    assert to_e164_br("123") is None
