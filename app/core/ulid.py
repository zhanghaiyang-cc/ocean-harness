"""Minimal ULID generator (48-bit ms timestamp + 80-bit randomness)."""

import os
import time

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_TIME_BITS = 48
_RANDOM_BYTES = 10


def new_ulid() -> str:
    value = ((int(time.time() * 1000) & ((1 << _TIME_BITS) - 1)) << 80) | int.from_bytes(
        os.urandom(_RANDOM_BYTES), "big"
    )
    chars: list[str] = []
    for _ in range(26):
        chars.append(ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(chars))