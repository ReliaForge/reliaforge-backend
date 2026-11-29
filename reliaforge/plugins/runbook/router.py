"""HTTP routes for the bundled runbook preview and schema-driven actions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, HTTPException, Query, status

from reliaforge.runbooks import (
    RunbookContext,
    RunbookPreviewDetails,
    RunbookRegistry,
    create_runbook_router,
)

from .models import DrainRegionParams, PurgeCacheNamespaceParams, RunbookPreview
from .service import RunbookUnavailableError

if TYPE_CHECKING:
    from .plugin import Plugin


def _preview_purge_namespace(params: PurgeCacheNamespaceParams) -> RunbookPreviewDetails:
    mode = "dry-run" if params.dry_run else "live purge"
    return RunbookPreviewDetails(
        target=params.namespace,
        summary=(
            f"Run {mode} on cache namespace {params.namespace} (up to {params.max_keys} keys)"
        ),
        warnings=(
            []
            if params.dry_run
            else [f"Cached entries in {params.namespace} will be evicted immediately."]
        ),
    )


def _preview_drain_region(params: DrainRegionParams) -> RunbookPreviewDetails:
    return RunbookPreviewDetails(
        target=params.region,
        summary=(
            f"Drain regional traffic from {params.region} over {params.grace_seconds}s "
            f"(reason: {params.reason})"
        ),
        warnings=[
            f"Ingress traffic to {params.region} will drop to zero weight.",
        ],
    )


def build_runbook_registry(plugin: Plugin) -> RunbookRegistry:
    """Construct the schema-driven runbook registry for the bundled runbook plugin."""

    registry = RunbookRegistry(
        title="Operations Runbooks",
        title_zh="运维手册",
        description="Deterministic in-memory operations runbooks built with typed Python schemas.",
        description_zh="基于类型化 Python Schema 构建的确定性内存运维手册。",
    )

    @registry.action(
        "service.health_check",
        "Service Health Snapshot",
        title_zh="服务健康巡检",
        description="Inspect the demo greeting dependency and runbook service state.",
        description_zh="检查 demo 问候依赖与运维手册服务的运行状态。",
        risk="safe",
        minimum_role="viewer",
        confirm=False,
    )
    async def service_health_check(ctx: RunbookContext) -> dict[str, object]:
        ctx.log("Inspecting bundled runbook service state")
        snapshot = plugin.require_service().health_snapshot()
        ctx.log(f"Verified demo.greeting response: {snapshot['greeting']}")
        ctx.log(f"Confirmed {snapshot['step_count']} configured preview steps")
        return {
            **snapshot,
            "summary": "Service health snapshot confirmed healthy",
        }

    @registry.action(
        "cache.purge_namespace",
        "Purge Cache Namespace",
        title_zh="清理缓存命名空间",
        description="Evict cached entries from one logical in-memory namespace.",
        description_zh="清理指定逻辑内存命名空间中的缓存条目。",
        risk="reversible",
        minimum_role="operator",
        confirm=True,
        preview_builder=_preview_purge_namespace,
    )
    async def cache_purge_namespace(
        params: PurgeCacheNamespaceParams,
        ctx: RunbookContext,
    ) -> dict[str, object]:
        ctx.log(
            f"Evaluating namespace {params.namespace} "
            f"(dry_run={params.dry_run}, max_keys={params.max_keys})"
        )
        result = plugin.require_service().purge_namespace(
            params.namespace,
            dry_run=params.dry_run,
            max_keys=params.max_keys,
        )
        ctx.log(str(result["summary"]))
        return dict(result)

    @registry.action(
        "traffic.drain_region",
        "Drain Regional Traffic",
        title_zh="摘除区域流量",
        description="Simulate draining ingress traffic from a deployment region.",
        description_zh="模拟从指定部署区域摘除入口流量。",
        risk="destructive",
        minimum_role="admin",
        confirm=True,
        preview_builder=_preview_drain_region,
    )
    async def traffic_drain_region(
        params: DrainRegionParams,
        ctx: RunbookContext,
    ) -> dict[str, object]:
        ctx.log(
            f"Draining region {params.region} with {params.grace_seconds}s grace period",
            level="WARNING",
        )
        result = plugin.require_service().drain_region(
            params.region,
            grace_seconds=params.grace_seconds,
            reason=params.reason,
        )
        ctx.log(f"Recorded drain rationale: {result['reason']}")
        ctx.log(str(result["summary"]))
        return dict(result)

    return registry


def create_router(plugin: Plugin) -> APIRouter:
    """Create the authenticated runbook preview and schema-driven action routes."""

    router = APIRouter(tags=["runbook"])

    @router.get("/preview", response_model=RunbookPreview)
    async def preview(
        title: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    ) -> RunbookPreview:
        try:
            return await plugin.preview(title)
        except RunbookUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Runbook plugin is not running",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            plugin.logger.error("runbook preview failed (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Internal server error",
            ) from exc

    router.include_router(create_runbook_router(plugin, build_runbook_registry(plugin)))
    return router
