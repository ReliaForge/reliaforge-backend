"""Typed domain and HTTP models for runbook previews and schema actions."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RunbookStep(BaseModel):
    """One ordered, descriptive step that is never executed."""

    model_config = ConfigDict(frozen=True)

    order: int = Field(ge=1)
    instruction: str = Field(min_length=1, max_length=300)


class RunbookPreview(BaseModel):
    """Deterministic read-only preview returned by the service and HTTP API."""

    model_config = ConfigDict(frozen=True)

    greeting: str
    title: str
    steps: tuple[RunbookStep, ...]


class PurgeCacheNamespaceParams(BaseModel):
    """Parameters for clearing one logical in-memory cache namespace."""

    model_config = ConfigDict(extra="forbid")

    namespace: Literal["edge-api", "static-assets", "session-index"] = Field(
        description="Logical cache namespace to purge.",
    )
    dry_run: bool = Field(
        default=False,
        description="Estimate matched keys without clearing entries.",
    )
    max_keys: int = Field(
        default=1000,
        ge=1,
        le=50000,
        description="Upper bound on keys cleared in a single execution.",
    )


class DrainRegionParams(BaseModel):
    """Parameters for draining regional ingress traffic."""

    model_config = ConfigDict(extra="forbid")

    region: Literal["us-east", "eu-central", "ap-northeast"] = Field(
        description="Target deployment region to drain.",
    )
    grace_seconds: int = Field(
        default=30,
        ge=5,
        le=300,
        description="Graceful connection drain interval in seconds.",
    )
    reason: str = Field(
        min_length=3,
        max_length=200,
        description="Operator change ticket or incident rationale.",
    )

    @field_validator("reason")
    @classmethod
    def reject_blank_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("reason must contain at least 3 non-whitespace characters")
        return cleaned
