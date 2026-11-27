"""FastAPI application factory for the public ReliaForge backend."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from reliaforge import __version__
from reliaforge.api.router import create_management_router
from reliaforge.assets import media_type_for_path, parse_safe_relative_parts, resolve_safe_file
from reliaforge.auth import build_management_auth
from reliaforge.config import AppSettings
from reliaforge.plugins.loader import discover_entry_point_roots
from reliaforge.plugins.manager import PluginManager
from reliaforge.runtime import RuntimeState


def create_app(settings: AppSettings | None = None) -> FastAPI:
    """Build an app from validated settings and manifest-first discovery."""

    runtime_settings = settings or AppSettings()
    bundled_root = Path(__file__).parent / "plugins"
    entry_point_roots = discover_entry_point_roots() if runtime_settings.plugin_entry_points else ()
    manager = PluginManager(
        plugin_roots=(
            bundled_root,
            *runtime_settings.external_plugin_paths(),
            *entry_point_roots,
        ),
        operation_timeout_seconds=runtime_settings.plugin_operation_timeout_seconds,
        event_handler_timeout_seconds=runtime_settings.event_handler_timeout_seconds,
        enabled_plugins=runtime_settings.enabled_plugins,
        disabled_plugins=runtime_settings.disabled_plugins,
    )
    manager.discover()
    manager.validate()
    runtime_state = RuntimeState()
    management_auth = build_management_auth(runtime_settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            async with asyncio.timeout(runtime_settings.app_startup_timeout_seconds):
                await manager.start_all()
            runtime_state.mark_ready()
            yield
        finally:
            runtime_state.mark_stopping()
            await manager.stop_all(runtime_settings.shutdown_timeout_seconds)

    expose_api_docs = runtime_settings.environment != "production"
    app = FastAPI(
        title="ReliaForge API",
        description="Plugin-based operations platform API",
        version=__version__,
        docs_url="/api/v1/docs" if expose_api_docs else None,
        redoc_url=None,
        openapi_url="/api/v1/openapi.json" if expose_api_docs else None,
        lifespan=lifespan,
    )
    app.state.plugin_manager = manager
    app.state.runtime_state = runtime_state
    app.state.settings = runtime_settings
    if runtime_settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=runtime_settings.cors_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Accept", "Content-Type"],
        )
    app.include_router(
        create_management_router(
            manager,
            management_auth,
            runtime_state,
            runtime_settings,
        )
    )
    for plugin_id, plugin_router in manager.routers():
        app.include_router(
            plugin_router,
            prefix=f"/api/v1/plugins/{plugin_id}",
            dependencies=[Depends(management_auth)],
        )
    _mount_console_spa(app, runtime_settings)
    return app


def _console_file_response(path: Path, *, cache_control: str) -> FileResponse:
    return FileResponse(
        path=path,
        media_type=media_type_for_path(path),
        headers={
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        },
    )


def _mount_console_spa(app: FastAPI, settings: AppSettings) -> None:
    if not settings.console_dir.strip():
        return
    console_root = Path(settings.console_dir).expanduser().resolve()
    index_path = resolve_safe_file(console_root, "index.html")
    if index_path is None:
        return

    @app.get("/{spa_path:path}", include_in_schema=False)
    async def serve_console_spa(spa_path: str) -> FileResponse:
        if spa_path == "api" or spa_path.startswith("api/"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
        if not spa_path:
            return _console_file_response(index_path, cache_control="no-cache")
        parts = parse_safe_relative_parts(spa_path)
        if parts is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
        resolved = resolve_safe_file(console_root, spa_path)
        if resolved is not None:
            is_hashed_asset = spa_path.startswith("assets/") and resolved != index_path
            cache_control = (
                "public, max-age=31536000, immutable"
                if settings.environment == "production" and is_hashed_asset
                else "no-cache"
            )
            return _console_file_response(resolved, cache_control=cache_control)
        candidate = console_root.joinpath(*parts)
        if candidate.is_symlink() or spa_path.startswith("assets/"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
        return _console_file_response(index_path, cache_control="no-cache")
