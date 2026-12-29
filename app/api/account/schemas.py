from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class AccountUserOut(CamelModel):
    user_id: str
    nickname: str
    email: str = ""
    phone: str = ""


class AuthTokenOut(CamelModel):
    token: str
    expires_at: str
    user: AccountUserOut


class RefreshOut(CamelModel):
    token: str
    expires_at: str
    access_token: str = ""
    access_expires_at: str = ""
    refresh_token: str = ""
    refresh_expires_at: str = ""


class MeOut(CamelModel):
    user_id: str
    nickname: str = ""
    email: str = ""
    phone: str = ""
    email_verified: bool = False
    client: str = ""
    expires_at: str
    device_id: str = ""
    token_type: str = ""


class SendCodeIn(CamelModel):
    email: str = Field(min_length=1, max_length=320)
    scene: str = Field(min_length=1, max_length=32)


class SendCodeOut(CamelModel):
    sent: bool = True
    cooldown_seconds: int = 60


class RegisterIn(CamelModel):
    email: str = Field(min_length=1, max_length=320)
    code: str = Field(min_length=1, max_length=12)
    password: str = Field(min_length=1, max_length=128)
    nickname: str = Field(default="", max_length=64)
    client: str = Field(default="app", max_length=16)


class LoginIn(CamelModel):
    account: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=128)
    client: str = Field(default="app", max_length=16)


class RefreshIn(CamelModel):
    client: str = Field(default="", max_length=16)


class ResetPasswordIn(CamelModel):
    email: str = Field(min_length=1, max_length=320)
    code: str = Field(min_length=1, max_length=12)
    new_password: str = Field(min_length=1, max_length=128)


class ChangePasswordIn(CamelModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class CancelAccountIn(CamelModel):
    code: str = Field(min_length=1, max_length=12)


class OkOut(CamelModel):
    ok: bool = True


class DeviceInfoIn(CamelModel):
    device_name: str = Field(default="", max_length=128)
    platform: str = Field(default="", max_length=16)
    model: str = Field(default="", max_length=128)
    os_version: str = Field(default="", max_length=64)
    app_version: str = Field(default="", max_length=64)
    app_version_code: int = 0
    package_name: str = Field(default="", max_length=128)
    cert_sha256: str = Field(default="", max_length=64)
    install_sha256: str = Field(default="", max_length=64)


class DeviceLoginIn(CamelModel):
    account: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=128)
    client: str = Field(default="app", max_length=16)
    device_id: str = Field(default="", max_length=36)


class DeviceCodeIn(CamelModel):
    enroll_id: str = Field(min_length=1, max_length=128)


class DeviceChallengeIn(CamelModel):
    enroll_id: str = Field(min_length=1, max_length=128)
    code: str = Field(default="", max_length=12)


class DeviceRegisterIn(CamelModel):
    challenge_id: str = Field(min_length=1, max_length=64)
    pubkey: str = Field(min_length=1, max_length=1024)
    key_alg: str = Field(default="ES256", max_length=16)
    signature: str = Field(min_length=1, max_length=1024)
    device: DeviceInfoIn
    attestation_chain: list[str] = Field(default_factory=list)


class DeviceTokenIn(CamelModel):
    challenge_id: str = Field(min_length=1, max_length=64)
    device_id: str = Field(min_length=1, max_length=36)
    signature: str = Field(min_length=1, max_length=1024)
