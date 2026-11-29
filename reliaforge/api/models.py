"""Pydantic v2 models shared by management endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from reliaforge.auth import ManagementRole
from reliaforge.plugins.contract import (
    FrontendNavItem,
    FrontendUiMode,
    PluginAction,
    PluginDependency,
    PluginHealth,
    PluginState,
)
from reliaforge.runtime import RuntimePhase


class OperatorIdentityResponse(BaseModel):
    """Authenticated caller identity and resolved RBAC role."""

    model_config = ConfigDict(extra="forbid")

    identity: str
    source: str
    role: ManagementRole
    groups: list[str]


class FrontendView(BaseModel):
    """Public console representation combining manifest hints and computed asset URLs."""

    model_config = ConfigDict(extra="forbid")

    category: str | None = None
    ui_mode: FrontendUiMode = "none"
    nav: list[FrontendNavItem] = Field(default_factory=list)
    provides_themes: list[str] = Field(default_factory=list)
    entry_url: str | None = None
    style_url: str | None = None


class PluginView(BaseModel):
    """Stable plugin catalog and detail representation."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    version: str
    description: str
    api_version: Literal["v1"]
    state: PluginState
    available_actions: list[PluginAction]
    dependencies: list[PluginDependency]
    capabilities: list[str]
    settings_schema: dict[str, JsonValue]
    frontend: FrontendView
    health: PluginHealth


class PluginListResponse(BaseModel):
    """Plugin catalog envelope."""

    plugins: list[PluginView]


class PluginCounts(BaseModel):
    """Health summary grouped by runtime state."""

    total: int = Field(ge=0)
    running: int = Field(ge=0)
    degraded: int = Field(ge=0)
    stopped: int = Field(ge=0)
    error: int = Field(ge=0)


class PlatformStatusResponse(BaseModel):
    """Side-effect-free plugin status summary for operators and the UI."""

    status: Literal["healthy", "degraded"]
    version: str
    plugins: PluginCounts


class LivenessResponse(BaseModel):
    """Process liveness response that does not inspect plugins or dependencies."""

    status: Literal["alive"] = "alive"
    version: str


class ReadinessResponse(BaseModel):
    """Process-local readiness snapshot."""

    status: Literal["ready", "not_ready"]
    version: str
    phase: RuntimePhase
