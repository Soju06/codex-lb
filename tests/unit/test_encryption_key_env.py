from __future__ import annotations

import hashlib
import hmac
import secrets
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.config import key_fingerprint
from app.core.config.settings import Settings, get_settings
from app.core.crypto import TokenEncryptor, get_or_create_key
from app.modules.proxy.http_bridge_forwarding import _sign_bridge_payload

pytestmark = pytest.mark.unit


def _clear_settings_cache() -> None:
    get_settings.cache_clear()


def test_encryption_key_rejects_empty_and_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_value = f"invalid-{secrets.token_hex(8)}"
    for candidate in ("", "   ", bad_value):
        monkeypatch.setenv("CODEX_LB_ENCRYPTION_KEY", candidate)
        with pytest.raises(ValidationError) as exc_info:
            Settings(_env_file=None)
        assert bad_value not in str(exc_info.value)
        assert bad_value not in repr(exc_info.value.errors(include_input=False))


def test_env_encryption_key_takes_precedence_over_file_and_skips_fs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_key = Fernet.generate_key()
    file_key = Fernet.generate_key()
    key_file = tmp_path / "missing-ro-dir" / "encryption.key"
    explicit_key = Fernet.generate_key()

    monkeypatch.setenv("CODEX_LB_ENCRYPTION_KEY", env_key.decode("utf-8"))
    monkeypatch.setenv("CODEX_LB_ENCRYPTION_KEY_FILE", str(key_file))
    _clear_settings_cache()
    try:
        with (
            patch.object(Path, "mkdir", side_effect=AssertionError("mkdir must not be called")),
            patch.object(Path, "write_bytes", side_effect=AssertionError("write_bytes must not be called")),
            patch.object(Path, "chmod", side_effect=AssertionError("chmod must not be called")),
        ):
            assert get_or_create_key(key_file=key_file) == env_key
            assert key_fingerprint.compute_encryption_key_fingerprint(key_file) == (
                f"sha256:{hashlib.sha256(env_key).hexdigest()}"
            )

            enc_from_env = TokenEncryptor(key_file=key_file)
            payload = f"tok-{secrets.token_hex(8)}"
            ciphertext = enc_from_env.encrypt(payload)
            assert TokenEncryptor(key=env_key).decrypt(ciphertext) == payload

            # Explicit key argument still has highest precedence.
            enc_explicit = TokenEncryptor(key=explicit_key, key_file=key_file)
            explicit_cipher = enc_explicit.encrypt(payload)
            assert Fernet(explicit_key).decrypt(explicit_cipher) == payload.encode("utf-8")

            # Bridge HMAC signing uses the same env key material.
            signed_body = '{"example":1}'
            expected_sig = hmac.new(env_key, signed_body.encode("utf-8"), hashlib.sha256).hexdigest()
            assert _sign_bridge_payload(signed_body) == expected_sig

        assert not key_file.exists()
        assert not key_file.parent.exists()
    finally:
        monkeypatch.delenv("CODEX_LB_ENCRYPTION_KEY", raising=False)
        monkeypatch.delenv("CODEX_LB_ENCRYPTION_KEY_FILE", raising=False)
        _clear_settings_cache()

    # Without env key, file-based behavior is preserved.
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_bytes(file_key)
    monkeypatch.setenv("CODEX_LB_ENCRYPTION_KEY_FILE", str(key_file))
    _clear_settings_cache()
    try:
        assert get_or_create_key() == file_key
    finally:
        _clear_settings_cache()


def test_env_encryption_key_strips_surrounding_whitespace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key = Fernet.generate_key()
    key_file = tmp_path / "encryption.key"
    key_file.write_bytes(key)

    monkeypatch.setenv("CODEX_LB_ENCRYPTION_KEY", f"  {key.decode('utf-8')}\n")
    _clear_settings_cache()
    try:
        assert get_or_create_key() == key
        env_fingerprint = key_fingerprint.compute_encryption_key_fingerprint()
    finally:
        monkeypatch.delenv("CODEX_LB_ENCRYPTION_KEY")
        _clear_settings_cache()

    # The same key read from a file (no trailing newline) gives the same fingerprint.
    assert key_fingerprint.compute_encryption_key_fingerprint(key_file) == env_fingerprint
