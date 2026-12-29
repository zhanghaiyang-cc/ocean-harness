"""AES-256-GCM codec for provider API keys.

The DB only ever stores ``enc:v1:`` ciphertext. Provider views expose a masked
hint and never the cipher or plaintext. The master key comes from
``OH_SECRET_KEY`` (base64, 32 bytes) or, for local convenience, is derived from
``OH_JWT_SECRET``. Changing the master key invalidates existing ciphertext; the
registry then falls back to environment configuration.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import settings

CIPHER_PREFIX = "enc:v1:"
_PURPOSE = "ocean-harness:llm-provider-key:v1"
_AAD = _PURPOSE.encode("ascii")
_SALT_BYTES = 16
_NONCE_BYTES = 12
_KEY_BYTES = 32
_MIN_CIPHER_BYTES = _SALT_BYTES + _NONCE_BYTES + 16


class SecretCodecError(RuntimeError):
    pass


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode((value + "=" * (-len(value) % 4)).encode("ascii"))


def _master_key() -> bytes:
    configured = (settings.secret_key or "").strip()
    if configured:
        try:
            key = _b64decode(configured)
        except Exception as exc:  # noqa: BLE001
            raise SecretCodecError("OH_SECRET_KEY must be base64") from exc
        if len(key) != _KEY_BYTES:
            raise SecretCodecError("OH_SECRET_KEY must decode to exactly 32 bytes")
        return key
    return hashlib.sha256(settings.jwt_secret.encode("utf-8")).digest()


def _derive(salt: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=salt,
        info=_PURPOSE.encode("ascii"),
    ).derive(_master_key())


def encrypt_secret(plaintext: str) -> str:
    value = (plaintext or "").strip()
    if not value:
        raise SecretCodecError("secret is empty")
    salt = os.urandom(_SALT_BYTES)
    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(_derive(salt)).encrypt(nonce, value.encode("utf-8"), _AAD)
    return CIPHER_PREFIX + _b64encode(salt + nonce + ciphertext)


def decrypt_secret(ciphertext: str) -> str:
    raw = (ciphertext or "").strip()
    if not raw.startswith(CIPHER_PREFIX):
        raise SecretCodecError("stored secret is not encrypted")
    try:
        blob = _b64decode(raw[len(CIPHER_PREFIX) :])
    except Exception as exc:  # noqa: BLE001
        raise SecretCodecError("secret cipher is malformed") from exc
    if len(blob) < _MIN_CIPHER_BYTES:
        raise SecretCodecError("secret cipher is truncated")
    salt = blob[:_SALT_BYTES]
    nonce = blob[_SALT_BYTES : _SALT_BYTES + _NONCE_BYTES]
    cipher = blob[_SALT_BYTES + _NONCE_BYTES :]
    try:
        plaintext = AESGCM(_derive(salt)).decrypt(nonce, cipher, _AAD)
    except Exception as exc:  # noqa: BLE001
        raise SecretCodecError("secret cipher cannot be decrypted") from exc
    return plaintext.decode("utf-8")


def mask_api_key(value: str) -> str:
    cleaned = (value or "").strip()
    if len(cleaned) < 12:
        return "***"
    return f"{cleaned[:3]}…{cleaned[-4:]}"


_LONG_TOKEN = re.compile(r"\b[A-Za-z0-9_\-]{16,}\b")
_AUTH_TOKEN = re.compile(
    r"(?i)\b(access_token|bearer|token|api[-_]?key)\s*[:= ]\s*([A-Za-z0-9._~+/-]{4,})"
)
_URL_SECRET = re.compile(r"(?i)([?&](?:access_token|token|api[-_]?key|key)=)([^&#\s]+)")


def _mask_tail(value: str) -> str:
    return f"***{value[-4:]}" if len(value) > 8 else "***"


def mask_url_secrets(url: str) -> str:
    """Mask credential-like query values while keeping the URL readable."""
    return _URL_SECRET.sub(lambda match: f"{match.group(1)}{_mask_tail(match.group(2))}", url or "")


def redact_secret_text(text: str, limit: int = 500) -> str:
    """Mask credential-looking strings in a provider error before returning it."""
    value = (text or "").strip()
    value = _AUTH_TOKEN.sub(
        lambda match: f"{match.group(1)} {_mask_tail(match.group(2))}", value
    )
    value = _LONG_TOKEN.sub(
        lambda match: f"{match.group(0)[:3]}***{match.group(0)[-4:]}"
        if len(match.group(0)) > 12
        else "***",
        value,
    )
    return value if len(value) <= limit else value[: limit - 3] + "..."


def secret_key_source() -> str:
    return "env" if (settings.secret_key or "").strip() else "derived-from-jwt"
