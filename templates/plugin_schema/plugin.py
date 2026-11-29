"""Lifecycle orchestration for {{plugin_name}}."""

from __future__ import annotations

from reliaforge.plugins.contract import BasePlugin, HealthStatus, PluginHealth, PluginManifest
from reliaforge.runbooks import create_runbook_router

from .actions import create_registry
from .settings import GeneratedRunbookSettings


class Plugin(BasePlugin):
    """Generated schema-driven runbook plugin entry point."""

    settings_class = GeneratedRunbookSettings

    def __init__(self, manifest: PluginManifest) -> None:
        super().__init__(manifest)
        self._running = False
        self.registry = create_registry()
        self.router = create_runbook_router(self, self.registry)

    async def _on_initialize(self) -> None:
        if self.context is None:
            raise RuntimeError("plugin context is unavailable")
        self.context.get_settings(GeneratedRunbookSettings)

    async def _on_start(self) -> None:
        if self.context is None:
            raise RuntimeError("plugin context is unavailable")
        self._running = True

    async def _on_stop(self) -> None:
        self._running = False

    def _on_health_check(self) -> PluginHealth:
        return PluginHealth(
            status=HealthStatus.HEALTHY if self._running else HealthStatus.DEGRADED,
            details={"running": self._running},
        )
