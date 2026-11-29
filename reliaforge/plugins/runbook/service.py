"""Pure in-memory runbook preview and deterministic schema operation behavior."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import JsonValue

from .models import RunbookPreview, RunbookStep
from .settings import RunbookSettings

_NAMESPACE_KEY_BASELINES: dict[str, int] = {
    "edge-api": 240,
    "static-assets": 850,
    "session-index": 120,
}


@runtime_checkable
class GreetingCapability(Protocol):
    """Caller-owned structural contract for the demo greeting capability."""

    def message(self) -> str: ...


class RunbookUnavailableError(RuntimeError):
    """Raised when a preview or action runs while the service is stopped."""


class RunbookService:
    """Build deterministic previews and pure in-memory runbook operations."""

    def __init__(
        self,
        settings: RunbookSettings,
        greeting: GreetingCapability,
    ) -> None:
        self._settings = settings
        self._greeting = greeting
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False

    def preview(self, title: str | None = None) -> RunbookPreview:
        """Return text that describes possible steps without side effects."""

        if not self._running:
            raise RunbookUnavailableError("runbook preview service is stopped")
        selected_title = title.strip() if title is not None else self._settings.title
        if not selected_title:
            raise ValueError("runbook title must not be blank")
        if len(selected_title) > 100:
            raise ValueError("runbook title is too long")
        steps = tuple(
            RunbookStep(order=index, instruction=instruction)
            for index, instruction in enumerate(self._settings.steps, start=1)
        )
        return RunbookPreview(
            greeting=self._greeting.message(),
            title=selected_title,
            steps=steps,
        )

    def health_snapshot(self) -> dict[str, JsonValue]:
        """Collect a deterministic in-memory snapshot from service and dependency state."""

        preview = self.preview()
        return {
            "status": "healthy",
            "service_running": self._running,
            "greeting": preview.greeting,
            "title": preview.title,
            "step_count": len(preview.steps),
        }

    def purge_namespace(
        self,
        namespace: str,
        *,
        dry_run: bool,
        max_keys: int,
    ) -> dict[str, JsonValue]:
        """Simulate purging cached entries in a logical namespace."""

        if not self._running:
            raise RunbookUnavailableError("runbook service is stopped")
        baseline = _NAMESPACE_KEY_BASELINES.get(namespace, 100)
        matched = min(baseline, max_keys)
        evicted = 0 if dry_run else matched
        return {
            "namespace": namespace,
            "dry_run": dry_run,
            "matched_keys": matched,
            "evicted_keys": evicted,
            "summary": (
                f"Dry-run matched {matched} keys in {namespace}"
                if dry_run
                else f"Purged {evicted} keys in {namespace}"
            ),
        }

    def drain_region(
        self,
        region: str,
        *,
        grace_seconds: int,
        reason: str,
    ) -> dict[str, JsonValue]:
        """Simulate draining regional ingress weight in memory."""

        if not self._running:
            raise RunbookUnavailableError("runbook service is stopped")
        cleaned_reason = reason.strip()
        return {
            "region": region,
            "grace_seconds": grace_seconds,
            "reason": cleaned_reason,
            "active_weight": 0,
            "drained": True,
            "summary": f"Drained regional traffic from {region} ({grace_seconds}s grace)",
        }
