"""Android Key Attestation verification for device enrollment.

Parses the KeyDescription extension (OID 1.3.6.1.4.1.11129.2.1.17) with a
minimal DER reader and checks: certificate chain to a configured root, the
attestation challenge, package name + signing certificate digest, key
properties, device lock / verified boot state, and that the attested key
matches the uploaded public key.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from app.core.config import settings

ATTESTATION_OID = "1.3.6.1.4.1.11129.2.1.17"
_DEFAULT_ROOTS_FILE = Path(__file__).resolve().parent.parent / "data" / "attestation_roots.pem"

# KeyMaster enum values
_LEVEL_NAMES = {0: "software", 1: "trusted_environment", 2: "strongbox"}
_ALG_EC = 3
_PURPOSE_SIGN = 2
_ORIGIN_GENERATED = 0
_BOOT_VERIFIED = 0


class _DerError(ValueError):
    pass


def _read_tlv(data: bytes, idx: int = 0) -> tuple[int, bool, bytes, int]:
    if idx >= len(data):
        raise _DerError("truncated tag")
    first = data[idx]
    idx += 1
    constructed = bool(first & 0x20)
    number = first & 0x1F
    if number == 0x1F:
        number = 0
        while True:
            if idx >= len(data):
                raise _DerError("truncated high tag")
            byte = data[idx]
            idx += 1
            number = (number << 7) | (byte & 0x7F)
            if not byte & 0x80:
                break
    if idx >= len(data):
        raise _DerError("truncated length")
    length = data[idx]
    idx += 1
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or idx + count > len(data):
            raise _DerError("bad length")
        length = int.from_bytes(data[idx : idx + count], "big")
        idx += count
    if idx + length > len(data):
        raise _DerError("truncated value")
    return number, constructed, data[idx : idx + length], idx + length


def _children(data: bytes) -> list[tuple[int, bool, bytes]]:
    items: list[tuple[int, bool, bytes]] = []
    idx = 0
    while idx < len(data):
        number, constructed, value, idx = _read_tlv(data, idx)
        items.append((number, constructed, value))
    return items


def _unwrap(value: bytes) -> tuple[int, bool, bytes]:
    number, constructed, inner, _end = _read_tlv(value, 0)
    return number, constructed, inner


def _int_value(value: bytes) -> int:
    return int.from_bytes(value, "big", signed=False)


def _parse_auth_list(items: list[tuple[int, bool, bytes]]) -> dict[int, bytes]:
    """Flatten an AuthorizationList sequence: tag number -> inner value."""
    result: dict[int, bytes] = {}
    for number, constructed, value in items:
        if constructed:
            try:
                inner_tag, inner_constructed, inner = _unwrap(value)
                result[number] = inner
                continue
            except _DerError:
                pass
        result[number] = value
    return result


def _parse_set_of_int(value: bytes) -> list[int]:
    out: list[int] = []
    for _number, _constructed, inner in _children(value):
        out.append(_int_value(inner))
    return out


def _parse_attestation_application_id(value: bytes) -> tuple[list[str], list[str]]:
    # value is the content of the explicit [709] wrapper -> OCTET STRING (or already inner)
    if value and value[0] == 0x04:
        _n, _c, value, _end = _read_tlv(value, 0)
    packages: list[str] = []
    digests: list[str] = []
    root = _children(value)
    if not root:
        return packages, digests
    app_id = root[0]
    top = _children(app_id[2])
    if len(top) >= 1:
        for _n, _c, pkg in _children(top[0][2]):
            fields = _children(pkg)
            if fields:
                packages.append(fields[0][2].decode("utf-8", "ignore"))
    if len(top) >= 2:
        for _n, _c, digest in _children(top[1][2]):
            digests.append(digest.hex().lower())
    return packages, digests


def _parse_key_description(ext_value: bytes) -> dict:
    _tag, _c, content, _end = _read_tlv(ext_value, 0)
    items = _children(content)
    if len(items) < 8:
        raise _DerError("KeyDescription too short")
    challenge = items[4][2]
    attestation_level = _int_value(items[1][2])
    keymaster_level = _int_value(items[3][2])
    software = _parse_auth_list(_children(items[6][2]))
    tee = _parse_auth_list(_children(items[7][2]))

    def find(tag: int) -> bytes | None:
        if tag in tee:
            return tee[tag]
        return software.get(tag)

    packages: list[str] = []
    digests: list[str] = []
    app_id_raw = find(709)
    if app_id_raw is not None:
        packages, digests = _parse_attestation_application_id(app_id_raw)

    root_locked: bool | None = None
    boot_state: int | None = None
    rot_raw = tee.get(704)
    if rot_raw is not None:
        if rot_raw and rot_raw[0] == 0x30:
            _n, _c, rot_content, _end = _read_tlv(rot_raw, 0)
        else:
            rot_content = rot_raw
        rot_fields = _children(rot_content)
        # Real attestations are untagged (OCTET, BOOLEAN, ENUMERATED, OCTET);
        # some tooling uses explicit tags [0]..[3]. Accept both shapes.
        if rot_fields and rot_fields[0][0] == 0:
            for item in rot_fields:
                if item[0] == 1:
                    inner = _unwrap(item[2])[2] if item[1] else item[2]
                    root_locked = bool(inner[0]) if inner else False
                elif item[0] == 2:
                    inner = _unwrap(item[2])[2] if item[1] else item[2]
                    boot_state = _int_value(inner) if inner else None
        else:
            for item in rot_fields:
                if item[0] == 1 and not item[1]:
                    root_locked = bool(item[2][0]) if item[2] else False
                elif item[0] == 10:
                    boot_state = _int_value(item[2])

    algorithm = _int_value(find(2)) if find(2) is not None else None
    key_size = _int_value(find(3)) if find(3) is not None else None
    origin = _int_value(find(7)) if find(7) is not None else None
    purposes = _parse_set_of_int(find(1)) if find(1) is not None else []
    digests_set = _parse_set_of_int(find(5)) if find(5) is not None else []
    return {
        "challenge": challenge,
        "attestation_security_level": attestation_level,
        "keymaster_security_level": keymaster_level,
        "packages": packages,
        "signature_digests": digests,
        "algorithm": algorithm,
        "key_size": key_size,
        "origin": origin,
        "purposes": purposes,
        "digests_set": digests_set,
        "device_locked": root_locked,
        "verified_boot_state": boot_state,
        "has_all_applications": 600 in tee or 600 in software,
    }


@dataclass
class AttestationResult:
    level: str = "none"
    status: str = "unverified"
    detail: dict = field(default_factory=dict)
    risk_flag: str = ""


def _load_roots() -> list[x509.Certificate]:
    candidates: list[Path] = []
    configured = (settings.device_attestation_root_certs_file or "").strip()
    if configured:
        candidates.append(Path(configured))
    candidates.append(_DEFAULT_ROOTS_FILE)
    for path in candidates:
        if not path.exists() or not path.is_file():
            continue
        data = path.read_bytes()
        try:
            certs = x509.load_pem_x509_certificates(data)
        except Exception:  # noqa: BLE001
            certs = []
        if certs:
            return certs
    return []


def _verify_cert_signature(child: x509.Certificate, issuer: x509.Certificate) -> None:
    public_key = issuer.public_key()
    if isinstance(public_key, ec.EllipticCurvePublicKey):
        public_key.verify(
            child.signature,
            child.tbs_certificate_bytes,
            ec.ECDSA(child.signature_hash_algorithm),
        )
    elif isinstance(public_key, rsa.RSAPublicKey):
        public_key.verify(
            child.signature,
            child.tbs_certificate_bytes,
            padding.PKCS1v15(),
            child.signature_hash_algorithm,
        )
    else:
        raise _DerError("unsupported issuer key type")


def _allowed_cert_digests() -> set[str]:
    raw = settings.device_attestation_cert_sha256s or ""
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def verify_android_attestation(
    chain_b64: list[str], *, nonce: str, expected_pubkey_b64: str
) -> AttestationResult:
    """Verify a hardware attestation chain; never raises."""
    if not settings.device_attestation_enabled:
        return AttestationResult(detail={"reason": "disabled"})
    if not chain_b64:
        return AttestationResult(detail={"reason": "no_chain"})
    try:
        certs = [
            x509.load_der_x509_certificate(base64.b64decode(item))
            for item in chain_b64
        ]
    except Exception as exc:  # noqa: BLE001
        return AttestationResult(
            status="failed",
            detail={"reason": "bad_chain_encoding", "error": str(exc)[:120]},
            risk_flag="attestation_invalid",
        )
    try:
        for index in range(len(certs) - 1):
            _verify_cert_signature(certs[index], certs[index + 1])
        roots = _load_roots()
        if not roots:
            return AttestationResult(
                status="failed",
                detail={"reason": "attestation_roots_missing"},
                risk_flag="attestation_invalid",
            )
        root_der = {cert.public_bytes(serialization.Encoding.DER) for cert in roots}
        if certs[-1].public_bytes(serialization.Encoding.DER) not in root_der:
            return AttestationResult(
                status="failed",
                detail={"reason": "untrusted_root"},
                risk_flag="attestation_invalid",
            )
        leaf = certs[0]
        leaf_pub = leaf.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        if base64.b64encode(leaf_pub).decode("ascii") != expected_pubkey_b64.strip():
            return AttestationResult(
                status="failed",
                detail={"reason": "pubkey_mismatch"},
                risk_flag="attestation_invalid",
            )
        ext = leaf.extensions.get_extension_for_oid(
            x509.ObjectIdentifier(ATTESTATION_OID)
        ).value
        desc = _parse_key_description(ext.value)
    except Exception as exc:  # noqa: BLE001
        return AttestationResult(
            status="failed",
            detail={"reason": "attestation_parse_failed", "error": str(exc)[:160]},
            risk_flag="attestation_invalid",
        )

    if desc["challenge"] != nonce.encode("utf-8"):
        return AttestationResult(
            status="failed",
            detail={"reason": "challenge_mismatch"},
            risk_flag="attestation_invalid",
        )
    package_name = settings.device_attestation_package_name
    if package_name not in desc["packages"]:
        return AttestationResult(
            status="failed",
            detail={"reason": "package_mismatch", "packages": desc["packages"]},
            risk_flag="attestation_invalid",
        )
    allowed = _allowed_cert_digests()
    matched = [d for d in desc["signature_digests"] if d in allowed]
    if not matched:
        return AttestationResult(
            status="failed",
            detail={"reason": "signing_cert_not_allowed"},
            risk_flag="attestation_invalid",
        )
    if desc["has_all_applications"]:
        return AttestationResult(
            status="failed",
            detail={"reason": "all_applications_forbidden"},
            risk_flag="attestation_invalid",
        )
    if desc["algorithm"] != _ALG_EC or desc["key_size"] != 256:
        return AttestationResult(
            status="failed",
            detail={"reason": "key_params_invalid"},
            risk_flag="attestation_invalid",
        )
    if _PURPOSE_SIGN not in (desc["purposes"] or []):
        return AttestationResult(
            status="failed",
            detail={"reason": "purpose_missing"},
            risk_flag="attestation_invalid",
        )
    if desc["origin"] != _ORIGIN_GENERATED:
        return AttestationResult(
            status="failed",
            detail={"reason": "key_not_generated"},
            risk_flag="attestation_invalid",
        )
    if desc["device_locked"] is not True or desc["verified_boot_state"] != _BOOT_VERIFIED:
        return AttestationResult(
            status="failed",
            detail={
                "reason": "boot_state_invalid",
                "device_locked": desc["device_locked"],
                "verified_boot_state": desc["verified_boot_state"],
            },
            risk_flag="attestation_invalid",
        )
    level_value = desc["attestation_security_level"]
    level_name = _LEVEL_NAMES.get(level_value, "software")
    level = "hardware" if level_value in (1, 2) else "software"
    detail = {
        "security_level": level_name,
        "package": package_name,
        "cert_sha256": matched[0],
        "key_size": desc["key_size"],
    }
    return AttestationResult(level=level, status="verified", detail=detail)


def pubkey_fingerprint(pubkey_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(pubkey_b64)).hexdigest()
