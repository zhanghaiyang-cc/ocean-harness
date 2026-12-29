"""Partial field encryption for ticket task cards (AES-256-GCM).

Only the middle segment of phone numbers / ID numbers is encrypted; the
marker is ⟦enc:v1:<base64url(nonce‖ciphertext‖tag)⟧ with AAD b"oh-field".
"""

import base64
import copy
import os
import re
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AAD = b"oh-field"
_MARKER_PREFIX = "⟦enc:v1:"
_MARKER_SUFFIX = "⟧"
_MARKER_RE = re.compile(r"⟦enc:v1:([A-Za-z0-9_-]+)⟧")

_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK_MAP = "10X98765432"


class FieldKeyMissing(RuntimeError):
    pass


def load_key() -> bytes | None:
    raw_path = settings.field_key_path
    if not raw_path:
        return None
    path = Path(raw_path)
    if not path.is_absolute():
        path = _REPO_ROOT / path
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return None
    return bytes.fromhex(text)


def _require_key() -> bytes:
    key = load_key()
    if key is None:
        raise FieldKeyMissing("field key missing or invalid: " + settings.field_key_path)
    return key


def encrypt_field(plaintext_mid: str) -> str:
    key = _require_key()
    nonce = os.urandom(12)
    blob = AESGCM(key).encrypt(nonce, plaintext_mid.encode("utf-8"), _AAD)
    payload = base64.urlsafe_b64encode(nonce + blob).rstrip(b"=").decode("ascii")
    return _MARKER_PREFIX + payload + _MARKER_SUFFIX


def _decrypt_segment(payload: str) -> str | None:
    key = load_key()
    if key is None:
        return None
    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        if len(raw) < 12 + 16:
            return None
        plain = AESGCM(key).decrypt(raw[:12], raw[12:], _AAD)
        return plain.decode("utf-8")
    except (InvalidTag, ValueError, UnicodeDecodeError):
        return None


def decrypt_text(text: str) -> str:
    def _replace(match: re.Match) -> str:
        plain = _decrypt_segment(match.group(1))
        return match.group(0) if plain is None else plain

    return _MARKER_RE.sub(_replace, text)


def is_valid_phone(phone: str) -> bool:
    return bool(_PHONE_RE.fullmatch(phone))


def is_valid_id(id_number: str) -> bool:
    if not re.fullmatch(r"\d{17}[\dX]", id_number):
        return False
    total = sum(int(ch) * w for ch, w in zip(id_number[:17], _ID_WEIGHTS))
    return _ID_CHECK_MAP[total % 11] == id_number[17]


def mask_phone(phone: str) -> str:
    if not is_valid_phone(phone):
        raise ValueError(f"invalid phone: {phone!r}")
    return phone[:3] + encrypt_field(phone[3:7]) + phone[7:]


def mask_id(id_number: str) -> str:
    if not is_valid_id(id_number):
        raise ValueError(f"invalid id_number: {id_number!r}")
    return id_number[:6] + encrypt_field(id_number[6:14]) + id_number[14:]


def encrypt_card(card: dict) -> dict:
    _require_key()
    result = copy.deepcopy(card)
    for passenger in result.get("passengers") or []:
        if passenger.get("phone"):
            passenger["phone"] = mask_phone(passenger["phone"])
        if passenger.get("id_number"):
            passenger["id_number"] = mask_id(passenger["id_number"])
    return result