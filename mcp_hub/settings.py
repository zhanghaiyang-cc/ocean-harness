from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class HubSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OH_", env_file=".env", extra="ignore")

    hub_token: str = ""
    hub_host: str = "127.0.0.1"
    hub_port: int = 8090
    hub_drain_seconds: float = 210.0
    hub_path: str = "/mcp"
    hub_db_url: str = (
        "mysql+aiomysql://oh_hub_ro:CHANGE_ME@127.0.0.1:3307/ocean_harness?charset=utf8mb4"
    )
    hub_config_ttl_seconds: int = 30
    hub_log_level: str = "INFO"

    # OH_SECRET_KEY：与 harness 共用同一把主密钥（base64，32 字节）。
    # 这里的声明只用于启动自检；真正的解密由 app.core.secret_codec 读同名 env。
    secret_key: str = ""

    # host_monitor 配置行缺失时的回退值（与 harness 同名变量保持一致）
    host_systemd_units: str = ""
    host_command_timeout_seconds: float = 5.0


@lru_cache
def get_settings() -> HubSettings:
    return HubSettings()