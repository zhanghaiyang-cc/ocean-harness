# Device Auth & Request Signing Protocol (v1)

Applies to Ocean Harness App (Android) and Workstation (Electron). Plaintext API
Key passthrough (third-party callers) is unchanged and does not require signing.
The website (`ocean_harness_site`) is a `web` client: short-lived access +
refresh tokens, no device keypair, no request signature.

## Keys and signatures

- Key: ECDSA P-256 (`prime256v1` / `secp256r1`), signature `SHA256withECDSA`,
  ASN.1 DER output, standard Base64.
- Public key sent to the server: X.509 SPKI DER, standard Base64.
- Public key fingerprint: `hex(sha256(SPKI DER))`, lowercase.
- Android: `KeyPairGenerator("EC")` + `ECGenParameterSpec("secp256r1")` in
  Android Keystore (`minSdk 26`). Workstation: Node `crypto` EC P-256, private
  key stored through Electron `safeStorage`.
- Per-device keys are generated on the device and never exported.

## Request signing

Required on every HTTP request to `/v1`, `/open/v1`, and on `/account/v1`
authenticated endpoints (`me`, `devices`, `logout`, `password`, `refresh`,
`ws-ticket`). Enrollment endpoints (`auth/code`, `auth/register`, `auth/login`,
`auth/password/reset`, `device/login`, `device/code`, `device/challenge`,
`device/register`, `device/token`) do not require signing.

Headers (with `Authorization: Bearer <accessToken>`):

```
X-OH-Device: <deviceId>
X-OH-Timestamp: <unix seconds>
X-OH-Nonce: <base64url, 16-32 random bytes, no padding>
X-OH-Signature: v1=<base64 DER ECDSA signature>
```

Canonical string (UTF-8, lines joined by `\n`, no trailing newline):

```
OH-REQ-V1
{METHOD}              # uppercase
{RAW_PATH}            # exact encoded path sent, e.g. /open/v1/sessions/a%20b
{RAW_QUERY}           # exact encoded query string without '?', empty when none
{DEVICE_ID}
{TIMESTAMP}
{NONCE}
{BODY_SHA256_HEX}     # lowercase hex sha256 of raw request body bytes
```

Empty body hash:
`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`

Server checks: headers present → timestamp within ±300s (clients compensate
clock skew using `serverTime` from login/challenge responses) → device belongs
to token user/client and is active → ECDSA signature valid → nonce not seen
before for this device (DB unique key) → body digest matches actual body.
`Content-Encoding` other than identity is rejected.

Error details use stable codes: `signature_required`, `signature_invalid`,
`timestamp_skew`, `timestamp_invalid`, `nonce_invalid`, `nonce_replayed`,
`device_mismatch`, `device_invalid`, `web_not_allowed`,
`unsupported_content_encoding`.

## Enrollment / login challenge signing

Canonical string:

```
OH-ENROLL-V1
{NONCE}               # challenge nonce from server
{PUBKEY_FP}           # hex(sha256(SPKI DER)) of the device public key
{CLIENT}              # app | workstation
{DEVICE_ID}           # empty on register, deviceId on /device/token
```

## Token model

- Access token: 30 minutes, prefix `ohu_`.
- Refresh token: 30 days, prefix `ohu_`, rotated on every refresh.
  Reusing an already-rotated refresh token revokes the whole token family,
  marks the device `risk_level=high` with `refresh_reuse`, and emits a device
  event.
- Device tokens bind `device_id`; web tokens bind `client=web` and no device.
- Refresh endpoint: `POST /account/v1/auth/refresh` with body
  `{"client":"app"|"workstation"|"web"}` and `Authorization: Bearer <refresh>`;
  device clients must sign it.
- WebSocket: `POST /account/v1/ws-ticket` (signed for device, Bearer for web)
  returns a one-time `ohwst_` ticket (30s); connect with `?ticket=...`.
  Account tokens are never accepted in URL query.

## Android Key Attestation

App enrollment sends the certificate chain (leaf → root, DER Base64). The
server verifies:

1. Chain signatures and that the root is in the configured trust bundle
   (`OH_DEVICE_ATTESTATION_ROOT_CERTS_FILE` or `app/data/attestation_roots.pem`;
   configure Google hardware attestation roots in production).
2. KeyDescription extension `1.3.6.1.4.1.11129.2.1.17`:
   - `attestationChallenge == challenge nonce`;
   - package name == `OH_DEVICE_ATTESTATION_PACKAGE_NAME`
     (default `com.oceanharness.app`);
   - signing certificate digest in `OH_DEVICE_ATTESTATION_CERT_SHA256S`;
   - EC P-256, purpose SIGN, origin GENERATED, no allApplications;
   - `rootOfTrust.deviceLocked == true`, `verifiedBootState == VERIFIED`;
   - leaf certificate public key == uploaded public key.
3. TEE/StrongBox security level → `attestation_level=hardware`; software
   level → `software`; both recorded `verified` when checks pass.

No chain (old devices / emulators) → enrollment still succeeds and is marked
`unverified`; failed checks mark `risk_flags += attestation_invalid` with
`risk_level=warning`. Unverified and freshly enrolled devices (24h) may be
subject to daily token limits (`OH_DEVICE_UNVERIFIED_DAILY_TOKENS`,
`OH_DEVICE_NEW_DEVICE_DAILY_TOKENS`).

Workstation has no hardware remote attestation: it reports `appVersion` and
`installSha256`; a hash that does not match a published `oh_client_release`
sets `risk_flags += install_hash_mismatch` (recorded, not rejected).

## Plaintext API Key passthrough

`Authorization: Bearer oh_...` or `X-API-Key: oh_...` (non-account tokens) is
authenticated by hash as before; no device or signature is required. Request
logs mark these with `auth_method=api_key`, `is_api_key=true`, terminal
`open-api`. Account-session whitelists are bypassed for device/web sessions
(default key only limits allowed models and daily token quotas); raw key
requests keep the existing operation/agent/role whitelist checks.

## Test vectors

See `docs/protocol/device-auth-vectors.json` (canonical strings and a sample
P-256 key/signature verified by backend and client unit tests).

## Deployment checklist

- Set `OH_DEVICE_ATTESTATION_CERT_SHA256S` to the App release signing
  certificate SHA-256 (lowercase hex, comma separated). Current App 1.4.0
  (versionCode 48) release keystore fingerprint:
  `73d588623ee180bc09c7743368c8dde3b205ef2ae07566ee187827b391833474`
  (keystore `ocean-release.jks` / alias `ocean` lives only on the build machine,
  never committed).
- Place the Google hardware attestation root certificates (RSA root 1 and
  ECDSA root 2, PEM bundle) at `app/data/attestation_roots.pem` or point
  `OH_DEVICE_ATTESTATION_ROOT_CERTS_FILE` at a PEM file on the server. Without
  a trust bundle, App attestation fails closed to `unverified` (enrollment
  still works through the verification-code + quota fallback).
- Switch `OH_ACCOUNT_LEGACY_CLIENTS_UPGRADE_REQUIRED=true` only after the new
  App / Workstation / website builds are published; existing `ohu_` tokens are
  revoked on the next boot and old App/Workstation clients must upgrade.
- Plaintext API Key callers are unaffected throughout.
