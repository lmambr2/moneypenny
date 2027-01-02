"""Shared OCR schema and frozen domain-profile records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field


class BaseOCRResult(BaseModel):
    """Strict OCR payload. Unknown keys are rejected; occluded fields stay null."""

    model_config = ConfigDict(extra="forbid")

    source_confidence: float = Field(ge=0.0, le=1.0)
    unreadable_fields: list[str] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DomainProfile:
    name: str
    persona_prompt: str
    command_groups: frozenset[str]
    mcp_tool_groups: frozenset[str]
    vision_routes: Mapping[str, type[BaseOCRResult]]
    drop_labels: frozenset[str]


@dataclass(frozen=True, slots=True)
class MergedProfileContext:
    names: tuple[str, ...]
    persona_prompt: str
    command_groups: frozenset[str]
    mcp_tool_groups: frozenset[str]
    vision_routes: Mapping[str, type[BaseOCRResult]]
    drop_labels: frozenset[str]
