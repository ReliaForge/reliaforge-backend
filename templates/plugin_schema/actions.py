"""Schema-driven runbook actions for {{plugin_name}}."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from reliaforge.runbooks import RunbookContext, RunbookPreviewDetails, RunbookRegistry

from .settings import GeneratedRunbookSettings


class DiagnosticCheckParams(BaseModel):
    """Parameters for running a diagnostic check."""

    model_config = ConfigDict(extra="forbid")

    target: str = Field(
        default="primary",
        min_length=1,
        max_length=64,
        description="Logical target identifier to inspect.",
    )
    mode: Literal["quick", "deep"] = Field(
        default="quick",
        description="Diagnostic inspection depth.",
    )


class PoolRefreshParams(BaseModel):
    """Parameters for refreshing a logical worker pool."""

    model_config = ConfigDict(extra="forbid")

    pool: Literal["default", "background"] = Field(
        default="default",
        description="Worker pool to refresh.",
    )
    dry_run: bool = Field(
        default=False,
        description="Preview affected workers without applying changes.",
    )


def _preview_diagnostic(params: DiagnosticCheckParams) -> RunbookPreviewDetails:
    return RunbookPreviewDetails(
        target=params.target,
        summary=f"Run {params.mode} diagnostic check on {params.target}",
    )


def _preview_pool_refresh(params: PoolRefreshParams) -> RunbookPreviewDetails:
    warnings = (
        [] if params.dry_run else [f"Workers in the {params.pool} pool will recycle cleanly."]
    )
    return RunbookPreviewDetails(
        target=params.pool,
        summary=f"Refresh {params.pool} worker pool (dry_run={params.dry_run})",
        warnings=warnings,
    )


def create_registry() -> RunbookRegistry:
    """Create the schema-driven runbook registry for {{plugin_name}}."""

    registry = RunbookRegistry(
        title="{{plugin_name}}",
        description="Schema-driven operations runbooks for {{plugin_name}}.",
    )

    @registry.action(
        "diagnostics.check",
        "Run Diagnostic Check",
        description="Execute an in-memory diagnostic check against a logical target.",
        risk="safe",
        minimum_role="viewer",
        confirm=False,
        preview_builder=_preview_diagnostic,
    )
    async def run_diagnostic(
        params: DiagnosticCheckParams,
        ctx: RunbookContext,
    ) -> dict[str, str]:
        env_label = "staging"
        if ctx.plugin.context is not None:
            env_label = ctx.plugin.context.get_settings(GeneratedRunbookSettings).environment_label
        ctx.log(f"Running {params.mode} diagnostic for {params.target} in {env_label}")
        return {
            "plugin_id": "{{plugin_id}}",
            "environment": env_label,
            "target": params.target,
            "mode": params.mode,
            "status": "healthy",
            "summary": f"Diagnostic {params.mode} check passed for {params.target}",
        }

    @registry.action(
        "pool.refresh",
        "Refresh Worker Pool",
        description="Recycle workers in a logical pool.",
        risk="reversible",
        minimum_role="operator",
        confirm=True,
        preview_builder=_preview_pool_refresh,
    )
    async def refresh_pool(
        params: PoolRefreshParams,
        ctx: RunbookContext,
    ) -> dict[str, object]:
        ctx.log(f"Evaluating worker pool {params.pool} (dry_run={params.dry_run})")
        recycled = 0 if params.dry_run else 4
        ctx.log(f"Processed {recycled} workers in {params.pool}")
        return {
            "pool": params.pool,
            "dry_run": params.dry_run,
            "recycled_workers": recycled,
            "summary": f"Processed {recycled} workers in {params.pool}",
        }

    return registry
