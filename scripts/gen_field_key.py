"""Generate the partial-field encryption key (one-time, never overwrite)."""

import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    target = ROOT / "data/oh_field_key.txt"
    if target.exists():
        print("密钥已存在，拒绝覆盖")
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(secrets.token_hex(32) + "\n", encoding="utf-8")
    target.chmod(0o600)
    print(f"密钥已生成：{target}")
    print("请妥善保管：密钥丢失将导致已加密数据永久无法解密")
    return 0


if __name__ == "__main__":
    sys.exit(main())