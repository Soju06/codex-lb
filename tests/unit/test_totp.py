from __future__ import annotations

import base64

import pyotp
import pytest

from app.core.auth.totp import _normalize_code, build_otpauth_uri, generate_totp_secret, verify_totp_code

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("code", ["1-２", "١ 2"])
def test_normalization_does_not_discard_non_ascii_decimal_digits(code: str) -> None:
    assert _normalize_code(code) == ""


def test_generate_totp_secret_is_valid_base32() -> None:
    secret = generate_totp_secret()
    assert secret
    assert secret == secret.upper()
    padding = "=" * (-len(secret) % 8)
    decoded = base64.b32decode(secret + padding, casefold=True)
    assert len(decoded) == 20


def test_verify_totp_blocks_replayed_time_step() -> None:
    secret = "JBSWY3DPEHPK3PXP"
    epoch = 1_700_000_000
    code = pyotp.TOTP(secret).at(epoch)

    first = verify_totp_code(secret, code, now_epoch=epoch, window=0)
    assert first.is_valid is True
    assert first.matched_step is not None

    replay = verify_totp_code(
        secret,
        code,
        now_epoch=epoch,
        window=0,
        last_verified_step=first.matched_step,
    )
    assert replay.is_valid is False
    assert replay.matched_step is None


def test_build_otpauth_uri_contains_issuer_and_account() -> None:
    uri = build_otpauth_uri("JBSWY3DPEHPK3PXP", account_name="dashboard", issuer="codex-lb")
    assert uri.startswith("otpauth://totp/")
    assert "issuer=codex-lb" in uri
    assert "secret=JBSWY3DPEHPK3PXP" in uri


@pytest.mark.parametrize("code", ["１２３４５６", "١٢٣٤٥٦", "۱۲۳۴۵۶", "123４５６", "²³⁴⁵⁶⁷"])
def test_verify_totp_rejects_non_ascii_digits(code: str) -> None:
    result = verify_totp_code("JBSWY3DPEHPK3PXP", code, now_epoch=1_700_000_000)
    assert result.is_valid is False
    assert result.matched_step is None


def test_verify_totp_accepts_formatted_ascii_code() -> None:
    secret = "JBSWY3DPEHPK3PXP"
    epoch = 1_700_000_000
    code = pyotp.TOTP(secret).at(epoch)
    result = verify_totp_code(secret, f" {code[:3]}-{code[3:]} ", now_epoch=epoch)
    assert result.is_valid is True
    assert result.matched_step == epoch // 30
