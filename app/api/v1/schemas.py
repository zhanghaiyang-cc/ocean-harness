"""Workstation (desktop) memory request/response models.

These live apart from ``app/api/open/schemas.py`` because they belong to the
workstation relay surface (``/v1``), not the open API. Responses are camelCase
to match the desktop client exactly, so input aliases follow the same rule.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.core.timeutils import UtcDateTime


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class WorkstationMemoryItem(CamelModel):
    id: str
    content: str
    manual: bool = False
    created_at: UtcDateTime
    updated_at: UtcDateTime


class WorkstationMemoryList(CamelModel):
    user_id: str
    profile_text: str = ""
    items: list[WorkstationMemoryItem] = Field(default_factory=list)
    updated_at: UtcDateTime


class MemoryCandidateIn(CamelModel):
    content: str = Field(default="", max_length=500)
    category: str = "none"
    confidence: float = 1.0


class MemoryCandidatesIn(CamelModel):
    session_id: str = Field(default="", max_length=64)
    turn: int | None = None
    candidates: list[MemoryCandidateIn] = Field(default_factory=list)
    context_digest: str = Field(default="", max_length=6000)


class MemoryCandidatesOut(CamelModel):
    accepted: bool = False
    duplicated: bool = False
    ops_count: int = 0
    profile_text: str = ""
    items: list[WorkstationMemoryItem] = Field(default_factory=list)
    updated_at: UtcDateTime


class MemoryItemUpsertIn(CamelModel):
    content: str = ""
    category: str = "none"


class MemoryItemOut(CamelModel):
    item: WorkstationMemoryItem
    profile_text: str = ""
    items: list[WorkstationMemoryItem] = Field(default_factory=list)
    updated_at: UtcDateTime


class MemoryDeleteOut(CamelModel):
    deleted: bool = True
    memory_id: str = ""
    profile_text: str = ""
    items: list[WorkstationMemoryItem] = Field(default_factory=list)
    updated_at: UtcDateTime


class MemoryClearOut(CamelModel):
    deleted: bool = True
    user_id: str = ""
    profile_text: str = ""
    items: list[WorkstationMemoryItem] = Field(default_factory=list)
    updated_at: UtcDateTime

class WorkstationConfigOut(CamelModel):
    revision: int = 0
    schema_version: int = 0
    config: dict[str, Any] | None = None
    updated_at: UtcDateTime | None = None


class WorkstationConfigIn(CamelModel):
    base_revision: int
    schema_version: int = Field(ge=1)
    config: dict[str, Any]
    device_id: str = Field(default="", max_length=64)
    device_name: str = Field(default="", max_length=128)
    client_version: str = Field(default="", max_length=64)


class WorkstationConfigSaved(CamelModel):
    revision: int
    schema_version: int
    updated_at: UtcDateTime
