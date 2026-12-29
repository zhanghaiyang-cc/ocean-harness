from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator

from app.core.config import settings


def check_chat_message_length(value: str) -> str:
    limit = int(settings.chat_message_max_chars)
    if len(value) > limit:
        raise ValueError(f"message 超过 {limit} 字符上限")
    return value


ChatMessageText = Annotated[str, AfterValidator(check_chat_message_length)]
