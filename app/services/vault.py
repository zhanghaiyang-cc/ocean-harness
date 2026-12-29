"""Sensitive-value vault: tokenize, resolve and reveal ID numbers / phones."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import os
import re
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ulid import new_ulid
from app.models.base import utcnow
from app.models.vault import Vault
from app.services import field_crypto

SORT_IDCARD = "IDCARD"
SORT_PHONENUM = "PHONENUM"
SORTS = (SORT_IDCARD, SORT_PHONENUM)

SOURCE_USER_INPUT = "user_input"
SOURCE_TOOL_OUTPUT = "tool_output"
SOURCE_CARD = "card"
SOURCE_REPLY = "reply"

VAULT_PROMPT_GUIDE = """敏感信息引用约定：
- 形如 <IDCARD:26位大写字母数字> / <PHONENUM:26位> 的文本，是用户本人历史提供过的
  敏感值的安全引用。它不是乱码、不是错误，也不是需要你解析的密文。
- 对用户而言，这个引用就代表该字段的真实值；客户端展示时会自动还原。
- 当用户询问自己之前提供过的身份证号/手机号时，只要上下文或“已知敏感引用”
  里存在对应条目，就按字段原样输出该引用，不得回答“不知道/没有记录”，
  不得改写大小写、增删空格、补全数字。
- 不得猜测、推导、校验或编造引用背后的真实值；需要核对时，只能把引用
  原样作为工具参数，由系统负责还原。
- 同一类型有多个引用且用户未指明时，先反问是哪一条，不要默认选择。
- 不要在回复中把引用称为“占位符、密文、系统标记”，直接当作字段值使用。"""

TOKEN_RE = re.compile(r"<(IDCARD|PHONENUM):([0-9A-HJKMNP-TV-Z]{26})>")
_ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")

_SALT = b"oh-vault"
_AES_INFO = b"ocean-harness:vault:v1"
_FP_INFO = b"ocean-harness:vault-fp:v1"
_CIPHER_PREFIX = "v1."


class VaultError(RuntimeError):
    pass


class VaultKeyMissing(VaultError):
    pass


class VaultDecryptError(VaultError):
    pass


class VaultTokenError(VaultError):
    pass


def _derive(info: bytes) -> bytes:
    source = field_crypto.load_key()
    if source is None:
        raise VaultKeyMissing("vault key missing: " + str(settings_path()))
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=_SALT, info=info).derive(source)


def settings_path() -> str:
    from app.core.config import settings

    return settings.field_key_path


def _aad(sort: str) -> bytes:
    return b"oh-vault:v1:" + sort.encode("ascii")


def encrypt_value(sort: str, plaintext: str) -> str:
    nonce = os.urandom(12)
    blob = AESGCM(_derive(_AES_INFO)).encrypt(nonce, plaintext.encode("utf-8"), _aad(sort))
    payload = base64.urlsafe_b64encode(nonce + blob).rstrip(b"=").decode("ascii")
    return _CIPHER_PREFIX + payload


def decrypt_value(sort: str, ciphertext: str) -> str:
    if not ciphertext.startswith(_CIPHER_PREFIX):
        raise VaultDecryptError("vault cipher is not v1")
    payload = ciphertext[len(_CIPHER_PREFIX) :]
    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        if len(raw) < 12 + 16:
            raise ValueError("truncated")
        plain = AESGCM(_derive(_AES_INFO)).decrypt(raw[:12], raw[12:], _aad(sort))
    except VaultError:
        raise
    except Exception as exc:  # noqa: BLE001 - cryptography raises InvalidTag/ValueError
        raise VaultDecryptError("vault cipher cannot be decrypted") from exc
    return plain.decode("utf-8")


def fingerprint(sort: str, plaintext: str) -> str:
    payload = sort.encode("ascii") + b"\x00" + plaintext.encode("utf-8")
    return hmac.new(_derive(_FP_INFO), payload, hashlib.sha256).hexdigest()


def mask_value(sort: str, plaintext: str) -> str:
    if sort == SORT_IDCARD:
        return plaintext[:4] + "*" * 10 + plaintext[-4:]
    return plaintext[:3] + "*" * 4 + plaintext[-4:]


def detect_sensitive(text: str) -> list[tuple[int, int, str, str]]:
    if not text:
        return []
    matches: list[tuple[int, int, str, str]] = []
    for match in _ID_RE.finditer(text):
        value = match.group(0)
        if value[-1] in "xX":
            value = value[:-1] + "X"
        if field_crypto.is_valid_id(value):
            matches.append((match.start(), match.end(), SORT_IDCARD, value))
    occupied = [(start, end) for start, end, _, _ in matches]
    for match in _PHONE_RE.finditer(text):
        if any(not (match.end() <= start or match.start() >= end) for start, end in occupied):
            continue
        value = match.group(0)
        if field_crypto.is_valid_phone(value):
            matches.append((match.start(), match.end(), SORT_PHONENUM, value))
    matches.sort(key=lambda item: item[0])
    return matches


def has_vault_tokens(value: Any) -> bool:
    if isinstance(value, str):
        return bool(TOKEN_RE.search(value))
    if isinstance(value, dict):
        return any(has_vault_tokens(item) for item in value.values())
    if isinstance(value, list):
        return any(has_vault_tokens(item) for item in value)
    return False


async def _get_or_create(
    db: AsyncSession,
    *,
    sort: str,
    plaintext: str,
    owner_id: str | None,
    api_key_id: str | None,
    source_kind: str = "",
) -> str:
    fp = fingerprint(sort, plaintext)
    conditions = [Vault.sort == sort, Vault.fingerprint == fp]
    if owner_id:
        conditions.append(Vault.owner_id == owner_id)
    else:
        conditions.append(Vault.owner_id.is_(None))
    existing = await db.scalar(select(Vault.id).where(*conditions))
    if existing:
        return existing
    row = Vault(
        id=new_ulid(),
        owner_id=owner_id or None,
        api_key_id=api_key_id or None,
        sort=sort,
        ciphertext=encrypt_value(sort, plaintext),
        fingerprint=fp,
        mask=mask_value(sort, plaintext),
        source_kind=source_kind or "",
    )
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
        return row.id
    except IntegrityError:
        existing = await db.scalar(select(Vault.id).where(*conditions))
        if existing:
            return existing
        raise


async def tokenize_text(
    db: AsyncSession,
    text: str,
    *,
    owner_id: str | None,
    api_key_id: str | None,
    source_kind: str = "",
) -> str:
    if not isinstance(text, str) or not text:
        return text
    matches = detect_sensitive(text)
    if not matches:
        return text
    cache: dict[tuple[str, str], str] = {}
    parts: list[str] = []
    cursor = 0
    for start, end, sort, value in matches:
        key = (sort, value)
        token = cache.get(key)
        if token is None:
            vault_id = await _get_or_create(
                db,
                sort=sort,
                plaintext=value,
                owner_id=owner_id,
                api_key_id=api_key_id,
                source_kind=source_kind,
            )
            token = f"<{sort}:{vault_id}>"
            cache[key] = token
        parts.append(text[cursor:start])
        parts.append(token)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


async def tokenize_obj(
    db: AsyncSession,
    value: Any,
    *,
    owner_id: str | None,
    api_key_id: str | None,
    source_kind: str = "",
) -> Any:
    if isinstance(value, str):
        return await tokenize_text(
            db,
            value,
            owner_id=owner_id,
            api_key_id=api_key_id,
            source_kind=source_kind,
        )
    if isinstance(value, dict):
        return {
            key: await tokenize_obj(
                db,
                item,
                owner_id=owner_id,
                api_key_id=api_key_id,
                source_kind=source_kind,
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            await tokenize_obj(
                db,
                item,
                owner_id=owner_id,
                api_key_id=api_key_id,
                source_kind=source_kind,
            )
            for item in value
        ]
    return value


async def _load_rows(db: AsyncSession, vault_ids: list[str]) -> dict[str, Vault]:
    if not vault_ids:
        return {}
    rows = (
        await db.execute(select(Vault).where(Vault.id.in_(vault_ids)))
    ).scalars().all()
    return {row.id: row for row in rows}


def _can_resolve(row: Vault, owner_id: str | None, api_key_id: str | None) -> bool:
    if row.status != "active":
        return False
    if row.owner_id is None:
        return not owner_id
    if row.owner_id != owner_id:
        return False
    if row.api_key_id and api_key_id and row.api_key_id != api_key_id:
        return False
    return True


async def resolve_text(
    db: AsyncSession,
    text: str,
    *,
    owner_id: str | None,
    api_key_id: str | None,
) -> str:
    if not isinstance(text, str) or not text:
        return text
    tokens = list(TOKEN_RE.finditer(text))
    if not tokens:
        return text
    rows = await _load_rows(db, list({match.group(2) for match in tokens}))
    parts: list[str] = []
    cursor = 0
    for match in tokens:
        row = rows.get(match.group(2))
        if row is None or row.sort != match.group(1) or not _can_resolve(row, owner_id, api_key_id):
            raise VaultTokenError(f"vault token not resolvable: {match.group(2)}")
        plaintext = decrypt_value(row.sort, row.ciphertext)
        parts.append(text[cursor : match.start()])
        parts.append(plaintext)
        cursor = match.end()
    parts.append(text[cursor:])
    return "".join(parts)


async def resolve_obj(
    db: AsyncSession,
    value: Any,
    *,
    owner_id: str | None,
    api_key_id: str | None,
) -> Any:
    if isinstance(value, str):
        return await resolve_text(db, value, owner_id=owner_id, api_key_id=api_key_id)
    if isinstance(value, dict):
        return {
            key: await resolve_obj(db, item, owner_id=owner_id, api_key_id=api_key_id)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            await resolve_obj(db, item, owner_id=owner_id, api_key_id=api_key_id)
            for item in value
        ]
    return value


async def tokenize_card(
    db: AsyncSession,
    card: dict,
    *,
    owner_id: str | None,
    api_key_id: str | None,
    source_kind: str = SOURCE_CARD,
) -> dict:
    result = copy.deepcopy(card)
    for passenger in result.get("passengers") or []:
        if not isinstance(passenger, dict):
            continue
        phone = str(passenger.get("phone") or "")
        if phone and not TOKEN_RE.search(phone) and field_crypto.is_valid_phone(phone):
            vault_id = await _get_or_create(
                db,
                sort=SORT_PHONENUM,
                plaintext=phone,
                owner_id=owner_id,
                api_key_id=api_key_id,
                source_kind=source_kind,
            )
            passenger["phone"] = f"<{SORT_PHONENUM}:{vault_id}>"
        id_number = str(passenger.get("id_number") or "")
        if (
            id_number
            and not TOKEN_RE.search(id_number)
            and field_crypto.is_valid_id(id_number.upper())
        ):
            normalized = id_number.upper()
            vault_id = await _get_or_create(
                db,
                sort=SORT_IDCARD,
                plaintext=normalized,
                owner_id=owner_id,
                api_key_id=api_key_id,
                source_kind=source_kind,
            )
            passenger["id_number"] = f"<{SORT_IDCARD}:{vault_id}>"
    return result


def _authorized(row: Vault, owner_id: str | None, api_key_id: str | None) -> bool:
    if row.status != "active" or not row.owner_id:
        return False
    if row.owner_id != owner_id:
        return False
    return row.api_key_id == api_key_id


def _item(row: Vault | None, *, value: str | None, revealed: bool) -> dict[str, Any]:
    if row is None:
        return {
            "vault_id": "",
            "sort": "",
            "mask": "",
            "value": None,
            "revealed": False,
            "found": False,
        }
    return {
        "vault_id": row.id,
        "sort": row.sort,
        "mask": row.mask,
        "value": value,
        "revealed": revealed,
        "found": True,
    }


async def reveal(
    db: AsyncSession,
    vault_ids: list[str],
    *,
    owner_id: str | None,
    api_key_id: str | None,
    allow_all: bool = False,
    mask_only: bool = False,
) -> list[dict[str, Any]]:
    unique_ids = list(dict.fromkeys(vault_ids))
    rows = await _load_rows(db, unique_ids)
    items: list[dict[str, Any]] = []
    for vault_id in unique_ids:
        row = rows.get(vault_id)
        if row is None:
            items.append({**_item(None, value=None, revealed=False), "vault_id": vault_id})
            continue
        authorized = (allow_all or _authorized(row, owner_id, api_key_id)) and row.status == "active"
        if not authorized:
            items.append(_item(row, value=None, revealed=False))
            continue
        if mask_only:
            # 只回掩码：不解密、不写 reveal 计数，供客户端渲染展示。
            items.append(_item(row, value=None, revealed=False))
            continue
        plaintext = decrypt_value(row.sort, row.ciphertext)
        row.reveal_count = int(row.reveal_count or 0) + 1
        row.last_revealed_at = utcnow()
        items.append(_item(row, value=plaintext, revealed=True))
    return items


async def masks(db: AsyncSession, vault_ids: list[str]) -> list[dict[str, Any]]:
    unique_ids = list(dict.fromkeys(vault_ids))
    rows = await _load_rows(db, unique_ids)
    items: list[dict[str, Any]] = []
    for vault_id in unique_ids:
        row = rows.get(vault_id)
        items.append(
            {
                "vault_id": vault_id,
                "sort": row.sort if row else "",
                "mask": row.mask if row else "",
                "found": row is not None,
            }
        )
    return items


async def owner_refs(
    db: AsyncSession, owner_id: str | None, *, limit: int = 20
) -> list[dict[str, str]]:
    """User-provided references only; tool/card rows never count as the user's own."""
    if not owner_id or limit <= 0:
        return []
    rows = (
        await db.execute(
            select(Vault)
            .where(
                Vault.owner_id == owner_id,
                Vault.status == "active",
                Vault.source_kind == SOURCE_USER_INPUT,
            )
            .order_by(Vault.created_at.desc(), Vault.id.desc())
            .limit(limit)
        )
    ).scalars().all()
    refs = [{"sort": row.sort, "token": f"<{row.sort}:{row.id}>"} for row in rows]
    refs.sort(
        key=lambda item: SORTS.index(item["sort"]) if item["sort"] in SORTS else len(SORTS)
    )
    return refs


async def render_owner_refs(
    db: AsyncSession, owner_id: str | None, *, limit: int = 20
) -> str:
    refs = await owner_refs(db, owner_id, limit=limit)
    if not refs:
        return ""
    lines = [f"- {item['sort']}: {item['token']}" for item in refs]
    header = (
        "已知敏感引用（用户历史提供；对用户而言它就是该字段的真实值，"
        "客户端展示时会自动还原）："
    )
    return header + "\n" + "\n".join(lines)


def _admin_replacement(
    row: Vault | None, sort: str, *, plaintext: bool
) -> str | None:
    if row is None or row.sort != sort or row.status != "active":
        return None
    if plaintext:
        try:
            return decrypt_value(row.sort, row.ciphertext)
        except VaultError:
            return row.mask or None
    return row.mask or None


async def render_texts_for_admin(
    db: AsyncSession, texts: list[str], *, plaintext: bool
) -> list[str]:
    """Admin message view: superuser gets plaintext, others get the stored mask."""
    ids: set[str] = set()
    for text in texts:
        for match in TOKEN_RE.finditer(text or ""):
            ids.add(match.group(2))
    rows = await _load_rows(db, list(ids))
    rendered: list[str] = []
    for text in texts:
        if not text or not TOKEN_RE.search(text):
            rendered.append(text)
            continue

        def _replace(match: re.Match, rows=rows) -> str:
            value = _admin_replacement(
                rows.get(match.group(2)), match.group(1), plaintext=plaintext
            )
            return value if value is not None else match.group(0)

        rendered.append(TOKEN_RE.sub(_replace, text))
    return rendered