"""Thin management HTTP routes over the plugin manager service."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Annotated, Protocol

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse

from reliaforge import __version__
from reliaforge.api.models import (
    LivenessResponse,
    OperatorIdentityResponse,
    PlatformStatusResponse,
    PluginListResponse,
    PluginView,
    ReadinessResponse,
)
from reliaforge.assets import media_type_for_path
from reliaforge.auth import (
    ManagementAuth,
    ManagementPrincipal,
    ManagementRole,
    current_principal,
    require_minimum_role,
    try_authenticate_connection,
)
from reliaforge.config import AppSettings
from reliaforge.logging import get_platform_logger
from reliaforge.plugins.manager import (
    PluginManager,
    PluginNotFoundError,
    PluginOperationError,
    PluginOperationTimeoutError,
)
from reliaforge.runtime import RuntimePhase, RuntimeState

logger = get_platform_logger()

_PRODUCTION_UI_EXTENSIONS = frozenset({".js", ".mjs", ".css", ".svg", ".woff2"})
_DEV_UI_EXTENSIONS = _PRODUCTION_UI_EXTENSIONS | frozenset({".map"})


class _LifecycleOperation(Protocol):
    def __call__(self, plugin_id: str, *, actor: str = "system") -> Awaitable[PluginView]: ...


def create_management_router(
    manager: PluginManager,
    management_auth: ManagementAuth,
    runtime_state: RuntimeState,
    settings: AppSettings | None = None,
) -> APIRouter:
    """Create the platform probes, status, catalog, lifecycle, and plugin UI routes."""

    resolved_settings = settings or AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
    )
    router = APIRouter(prefix="/api/v1", tags=["platform"])
    router.include_router(_create_probe_router(runtime_state))
    router.include_router(_create_identity_router(management_auth))
    router.include_router(_create_catalog_router(manager, resolved_settings))
    router.include_router(_create_lifecycle_router(manager, management_auth))
    router.include_router(_create_ui_router(manager, management_auth, resolved_settings))
    return router


def _create_probe_router(runtime_state: RuntimeState) -> APIRouter:
    router = APIRouter()

    @router.get("/live", response_model=LivenessResponse)
    async def live() -> LivenessResponse:
        return LivenessResponse(version=__version__)

    @router.get(
        "/ready",
        response_model=ReadinessResponse,
        responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
    )
    async def ready() -> ReadinessResponse | JSONResponse:
        phase = runtime_state.phase
        snapshot = ReadinessResponse(
            status="ready" if phase is RuntimePhase.READY else "not_ready",
            version=__version__,
            phase=phase,
        )
        if phase is not RuntimePhase.READY:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=snapshot.model_dump(mode="json"),
            )
        return snapshot

    return router


def _create_identity_router(management_auth: ManagementAuth) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/me",
        response_model=OperatorIdentityResponse,
        dependencies=[Depends(management_auth)],
    )
    async def get_me(
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> OperatorIdentityResponse:
        return OperatorIdentityResponse(
            identity=principal.identity,
            source=principal.source,
            role=principal.role,
            groups=list(principal.groups),
        )

    return router


def _create_catalog_router(manager: PluginManager, settings: AppSettings) -> APIRouter:
    router = APIRouter()

    @router.get("/status", response_model=PlatformStatusResponse)
    async def platform_status() -> PlatformStatusResponse:
        return manager.platform_status()

    @router.get("/plugins", response_model=PluginListResponse)
    async def list_plugins(request: Request) -> PluginListResponse:
        principal = try_authenticate_connection(request, settings)
        role: ManagementRole = principal.role if principal is not None else "viewer"
        return manager.list_views(role=role)

    @router.get("/plugins/{plugin_id}", response_model=PluginView)
    async def get_plugin(plugin_id: str, request: Request) -> PluginView:
        principal = try_authenticate_connection(request, settings)
        role: ManagementRole = principal.role if principal is not None else "viewer"
        try:
            return manager.get_view(plugin_id, role=role)
        except PluginNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return router


def _create_lifecycle_router(
    manager: PluginManager,
    management_auth: ManagementAuth,
) -> APIRouter:
    router = APIRouter()
    admin_dependencies = [Depends(management_auth), Depends(require_minimum_role("admin"))]

    @router.post(
        "/plugins/{plugin_id}/start",
        response_model=PluginView,
        dependencies=admin_dependencies,
    )
    async def start_plugin(
        plugin_id: str,
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> PluginView:
        return await _run_operation(manager.start_plugin, plugin_id, principal.identity)

    @router.post(
        "/plugins/{plugin_id}/stop",
        response_model=PluginView,
        dependencies=admin_dependencies,
    )
    async def stop_plugin(
        plugin_id: str,
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> PluginView:
        return await _run_operation(manager.stop_plugin, plugin_id, principal.identity)

    @router.post(
        "/plugins/{plugin_id}/restart",
        response_model=PluginView,
        dependencies=admin_dependencies,
    )
    async def restart_plugin(
        plugin_id: str,
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> PluginView:
        return await _run_operation(manager.restart_plugin, plugin_id, principal.identity)

    return router


def _create_ui_router(
    manager: PluginManager,
    management_auth: ManagementAuth,
    settings: AppSettings,
) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/plugins/{plugin_id}/ui/{asset_path:path}",
        dependencies=[Depends(management_auth)],
        response_class=FileResponse,
        responses={status.HTTP_404_NOT_FOUND: {"description": "Plugin or UI asset not found"}},
    )
    async def get_plugin_ui_asset(
        plugin_id: str,
        asset_path: str,
        v: str | None = None,
    ) -> FileResponse:
        try:
            resolved = manager.resolve_ui_asset(plugin_id, asset_path)
        except PluginNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        if resolved is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="UI asset not found")

        resolved_path, digest = resolved
        suffix = resolved_path.suffix.lower()
        allowed_extensions = (
            _PRODUCTION_UI_EXTENSIONS
            if settings.environment == "production"
            else _DEV_UI_EXTENSIONS
        )
        if suffix not in allowed_extensions:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="UI asset not found")

        cache_control = (
            "private, max-age=31536000, immutable"
            if settings.environment == "production" and v == digest
            else "no-cache"
        )
        return FileResponse(
            path=resolved_path,
            media_type=media_type_for_path(resolved_path),
            headers={
                "Cache-Control": cache_control,
                "X-Content-Type-Options": "nosniff",
            },
        )

    return router


async def _run_operation(
    operation: _LifecycleOperation,
    plugin_id: str,
    actor: str,
) -> PluginView:
    try:
        return await operation(plugin_id, actor=actor)
    except PluginNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PluginOperationTimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Plugin operation timed out",
        ) from exc
    except PluginOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Plugin operation timed out",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("plugin management operation failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        ) from exc
