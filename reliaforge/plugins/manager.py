"""Plugin discovery, validation, lifecycle orchestration, and public views."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from starlette.routing import compile_path

from reliaforge import __version__
from reliaforge.api.models import (
    FrontendView,
    PlatformStatusResponse,
    PluginCounts,
    PluginListResponse,
    PluginView,
)
from reliaforge.assets import resolve_safe_file
from reliaforge.auth import ManagementRole
from reliaforge.events import EventBus, PluginEvent
from reliaforge.logging import get_platform_logger
from reliaforge.plugins.context import PluginContext
from reliaforge.plugins.contract import (
    BasePlugin,
    HealthStatus,
    PluginAction,
    PluginHealth,
    PluginManifest,
    PluginState,
)
from reliaforge.plugins.dependency import DependencyResolver
from reliaforge.plugins.loader import PluginCandidate, PluginLoader, PluginLoadError
from reliaforge.plugins.settings import (
    PluginSettings,
    empty_settings_schema,
    load_plugin_settings,
    public_settings_schema,
)
from reliaforge.services import ServiceContainer

RESERVED_PLUGIN_PATHS = frozenset({"/start", "/stop", "/restart"})
RESERVED_PLUGIN_PREFIXES = frozenset({"/ui"})
LIFECYCLE_EVENT_TOPIC = "platform.plugin.lifecycle"


class PluginNotFoundError(LookupError):
    """Raised when a management operation targets an unknown plugin."""


class PluginOperationError(RuntimeError):
    """Raised when dependencies or lifecycle state reject an operation."""


class PluginOperationTimeoutError(PluginOperationError):
    """Raised when a lifecycle operation exceeds its configured deadline."""


@dataclass
class PluginRecord:
    """Static candidate plus optional runtime instance and safe load error."""

    candidate: PluginCandidate
    instance: BasePlugin | None = None
    error_reason: str | None = None

    @property
    def manifest(self) -> PluginManifest:
        return self.candidate.manifest


class PluginManager:
    """Own one process-local set of discovered plugin records."""

    def __init__(
        self,
        plugin_roots: Iterable[Path],
        operation_timeout_seconds: float,
        event_handler_timeout_seconds: float,
        *,
        enabled_plugins: Iterable[str] = (),
        disabled_plugins: Iterable[str] = (),
        environment: Literal["development", "test", "production"] = "development",
    ) -> None:
        self._plugin_roots = self._deduplicate_roots(plugin_roots)
        self._operation_timeout_seconds = operation_timeout_seconds
        self._enabled_plugins = frozenset(item.strip() for item in enabled_plugins if item.strip())
        self._disabled_plugins = frozenset(
            item.strip() for item in disabled_plugins if item.strip()
        )
        self._environment = environment
        self._loader = PluginLoader()
        self._resolver = DependencyResolver()
        self._services = ServiceContainer()
        self._events = EventBus(event_handler_timeout_seconds)
        self._logger = get_platform_logger()
        self._candidates: dict[str, PluginCandidate] = {}
        self._records: dict[str, PluginRecord] = {}
        self._startup_order: tuple[str, ...] = ()
        self._asset_hash_cache: dict[Path, tuple[int, int, str]] = {}
        self._production_ui_assets: dict[tuple[str, str], tuple[Path, str] | None] = {}
        self._production_frontend_views: dict[str, FrontendView] = {}
        self._operation_lock = asyncio.Lock()
        self._discovered = False
        self._validated = False

    @staticmethod
    def _deduplicate_roots(plugin_roots: Iterable[Path]) -> tuple[Path, ...]:
        roots: list[Path] = []
        seen: set[Path] = set()
        for root in plugin_roots:
            resolved = root.resolve()
            if resolved not in seen:
                seen.add(resolved)
                roots.append(root)
        return tuple(roots)

    def _is_candidate_selected(self, plugin_id: str) -> bool:
        if self._enabled_plugins and plugin_id not in self._enabled_plugins:
            return False
        return plugin_id not in self._disabled_plugins

    def discover(self) -> None:
        """Discover configured roots once, apply filters, and reject duplicate selected IDs."""

        if self._discovered:
            raise PluginOperationError("plugin discovery can only run once")
        self._discovered = True
        discovered: dict[str, PluginCandidate] = {}
        for root in self._plugin_roots:
            for candidate in self._loader.discover_root(root):
                plugin_id = candidate.manifest.id
                if not self._is_candidate_selected(plugin_id):
                    continue
                if plugin_id in discovered:
                    raise PluginOperationError(f"duplicate plugin id: {plugin_id}")
                discovered[plugin_id] = candidate
        self._candidates = discovered

    def validate(self) -> None:
        """Validate the static graph, then isolate individual code-load failures."""

        if not self._discovered:
            raise PluginOperationError("plugin discovery must run before validation")
        if self._validated:
            raise PluginOperationError("plugin validation can only run once")
        manifests = tuple(candidate.manifest for candidate in self._candidates.values())
        self._validate_capability_ownership(manifests)
        startup_order = self._resolver.resolve(manifests)
        records = {
            plugin_id: PluginRecord(candidate=candidate)
            for plugin_id, candidate in self._candidates.items()
        }
        for plugin_id in startup_order:
            record = records[plugin_id]
            unavailable = [
                dependency.id
                for dependency in record.manifest.dependencies
                if not dependency.optional and records[dependency.id].instance is None
            ]
            if unavailable:
                record.error_reason = "dependency_unavailable"
                continue
            try:
                plugin = self._loader.load(record.candidate)
            except PluginLoadError:
                record.error_reason = "load_error"
                continue
            if self._has_reserved_route(plugin.router):
                self._loader.unload(record.candidate)
                record.error_reason = "reserved_route"
                continue
            if plugin.settings_class is not None and (
                not isinstance(plugin.settings_class, type)
                or not issubclass(plugin.settings_class, PluginSettings)
            ):
                self._loader.unload(record.candidate)
                record.error_reason = "load_error"
                continue
            plugin.mark_validated()
            record.instance = plugin

        self._records = records
        self._startup_order = startup_order
        self._validated = True
        if self._environment == "production":
            self._precompute_production_ui_assets()

    def _precompute_production_ui_assets(self) -> None:
        for plugin_id, record in self._records.items():
            if record.manifest.frontend.ui_mode == "esm":
                for asset_name in ("entry.js", "style.css"):
                    self._production_ui_assets[(plugin_id, asset_name)] = (
                        self._resolve_ui_asset_uncached(record, asset_name)
                    )
            self._production_frontend_views[plugin_id] = self._compute_frontend_view(record)

    async def start_all(self) -> None:
        """Start loaded plugins in dependency order while isolating failures."""

        for plugin_id in self._startup_order:
            record = self._records[plugin_id]
            if record.instance is None:
                continue
            try:
                await self._start_plugin(plugin_id)
            except PluginOperationError:
                if record.instance.state is not PluginState.ERROR:
                    record.instance.mark_error("dependency_unavailable")

    async def stop_all(self, timeout_seconds: float | None = None) -> None:
        """Stop every loaded plugin in reverse order within one shared budget."""

        plugins = [
            plugin
            for plugin_id in reversed(self._startup_order)
            if (plugin := self._records[plugin_id].instance) is not None
        ]
        if not plugins:
            return

        loop = asyncio.get_running_loop()
        deadline = loop.time() + (
            self._operation_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        try:
            await self._acquire_operation_lock(deadline)
        except TimeoutError:
            return
        try:
            for index, plugin in enumerate(plugins):
                remaining_plugins = len(plugins) - index
                remaining_seconds = max(0.0, deadline - loop.time())
                slot_timeout = remaining_seconds / remaining_plugins
                try:
                    async with asyncio.timeout(slot_timeout):
                        await plugin.stop()
                except TimeoutError:
                    plugin.mark_error("shutdown_timeout")
                except Exception:
                    plugin.mark_error("shutdown_failure")
        finally:
            self._operation_lock.release()

    async def start_plugin(self, plugin_id: str, *, actor: str = "system") -> PluginView:
        """Start one plugin after checking all required dependencies."""

        return await self._run_audited_lifecycle(
            plugin_id,
            action=PluginAction.START,
            actor=actor,
            operation=lambda deadline: self._start_plugin(plugin_id, deadline),
        )

    async def stop_plugin(self, plugin_id: str, *, actor: str = "system") -> PluginView:
        """Stop one plugin unless an active required dependent still needs it."""

        return await self._run_audited_lifecycle(
            plugin_id,
            action=PluginAction.STOP,
            actor=actor,
            operation=lambda deadline: self._stop_plugin_locked(plugin_id, deadline),
        )

    async def restart_plugin(self, plugin_id: str, *, actor: str = "system") -> PluginView:
        """Stop, reinitialize, and restart one plugin without reloading its code."""

        return await self._run_audited_lifecycle(
            plugin_id,
            action=PluginAction.RESTART,
            actor=actor,
            operation=lambda deadline: self._restart_plugin_locked(plugin_id, deadline),
        )

    async def _run_audited_lifecycle(
        self,
        plugin_id: str,
        *,
        action: PluginAction,
        actor: str,
        operation: Callable[[float], Awaitable[None]],
    ) -> PluginView:
        deadline = asyncio.get_running_loop().time() + self._operation_timeout_seconds
        outcome = "failed"
        lock_acquired = False
        cancelled = False
        try:
            await self._acquire_operation_lock(deadline)
            lock_acquired = True
            await operation(deadline)
            view = self.get_view(plugin_id)
            outcome = "succeeded"
            return view
        except asyncio.CancelledError:
            cancelled = True
            outcome = "cancelled"
            raise
        finally:
            if lock_acquired:
                self._operation_lock.release()
            state_value = self._safe_state_value(plugin_id)
            self._log_lifecycle_audit(
                action=action.value,
                plugin_id=plugin_id,
                actor=actor,
                outcome=outcome,
                state_value=state_value,
            )
            if not cancelled:
                await self._publish_lifecycle_audit(
                    action=action.value,
                    plugin_id=plugin_id,
                    actor=actor,
                    outcome=outcome,
                    state_value=state_value,
                    deadline=deadline,
                )

    async def _stop_plugin_locked(self, plugin_id: str, deadline: float) -> None:
        plugin = self._get_runtime_plugin(plugin_id)
        active_dependents = self._active_dependents(plugin_id)
        if active_dependents:
            joined = ", ".join(active_dependents)
            raise PluginOperationError(f"active dependents prevent stop: {joined}")
        async with asyncio.timeout(self._remaining_seconds(deadline)):
            if not await plugin.stop():
                raise PluginOperationError(f"plugin stop failed: {plugin_id}")

    async def _restart_plugin_locked(self, plugin_id: str, deadline: float) -> None:
        plugin = self._get_runtime_plugin(plugin_id)
        active_dependents = self._active_dependents(plugin_id)
        if active_dependents:
            joined = ", ".join(active_dependents)
            raise PluginOperationError(f"active dependents prevent restart: {joined}")
        async with asyncio.timeout(self._remaining_seconds(deadline)):
            if plugin.state not in {PluginState.STOPPED, PluginState.VALIDATED}:
                if not await plugin.stop():
                    raise PluginOperationError(f"plugin stop failed: {plugin_id}")
        await self._start_plugin(plugin_id, deadline)

    @staticmethod
    def _sanitize_log_token(value: str) -> str:
        return "".join(
            ch.encode("unicode_escape").decode("ascii")
            if ch == "\\" or ord(ch) < 0x20 or ord(ch) == 0x7F
            else ch
            for ch in value
        )

    def _log_lifecycle_audit(
        self,
        *,
        action: str,
        plugin_id: str,
        actor: str,
        outcome: str,
        state_value: str,
    ) -> None:
        self._logger.info(
            "plugin lifecycle audit action=%s plugin_id=%s actor=%s outcome=%s state=%s",
            action,
            self._sanitize_log_token(plugin_id),
            self._sanitize_log_token(actor),
            outcome,
            state_value,
        )

    async def _publish_lifecycle_audit(
        self,
        *,
        action: str,
        plugin_id: str,
        actor: str,
        outcome: str,
        state_value: str,
        deadline: float,
    ) -> None:
        remaining = self._remaining_seconds(deadline)
        if remaining <= 0:
            return
        try:
            async with asyncio.timeout(remaining):
                await self._events.publish(
                    PluginEvent(
                        topic=LIFECYCLE_EVENT_TOPIC,
                        plugin_id="platform",
                        payload={
                            "actor": actor,
                            "plugin_id": plugin_id,
                            "action": action,
                            "outcome": outcome,
                            "state": state_value,
                        },
                    )
                )
        except TimeoutError:
            self._logger.warning(
                "plugin lifecycle audit publish timed out action=%s plugin_id=%s",
                action,
                self._sanitize_log_token(plugin_id),
            )

    def _safe_state_value(self, plugin_id: str) -> str:
        record = self._records.get(plugin_id)
        if record is None:
            return "unknown"
        if record.instance is None:
            return PluginState.ERROR.value
        return record.instance.state.value

    def list_views(self, *, role: ManagementRole = "admin") -> PluginListResponse:
        """Return a deterministic catalog, including isolated failure records."""

        return PluginListResponse(
            plugins=[self.get_view(plugin_id, role=role) for plugin_id in sorted(self._records)]
        )

    def get_view(self, plugin_id: str, *, role: ManagementRole = "admin") -> PluginView:
        """Build one stable API representation from its record and health snapshot."""

        record = self._get_record(plugin_id)
        manifest = record.manifest
        if record.instance is None:
            state = PluginState.ERROR
            health = PluginHealth(
                status=HealthStatus.ERROR,
                details={"reason": record.error_reason or "load_error"},
            )
            settings_schema = empty_settings_schema()
        else:
            state = record.instance.state
            health = record.instance.health()
            settings_schema = public_settings_schema(record.instance.settings_class)
        return PluginView(
            id=manifest.id,
            name=manifest.name,
            version=manifest.version,
            description=manifest.description,
            api_version=manifest.api_version,
            state=state,
            available_actions=list(self._available_actions(plugin_id, record, role=role)),
            dependencies=list(manifest.dependencies),
            capabilities=list(manifest.capabilities),
            settings_schema=settings_schema,
            frontend=self._build_frontend_view(record),
            health=health,
        )

    def resolve_ui_asset(self, plugin_id: str, asset_path: str) -> tuple[Path, str] | None:
        """Safely resolve a static UI asset under <plugin_dir>/ui/dist and hash it."""

        record = self._get_record(plugin_id)
        if record.manifest.frontend.ui_mode != "esm":
            return None
        if self._environment == "production":
            cache_key = (plugin_id, asset_path)
            if cache_key in self._production_ui_assets:
                return self._production_ui_assets[cache_key]
            resolved = self._resolve_ui_asset_uncached(record, asset_path)
            if resolved is not None:
                self._production_ui_assets[cache_key] = resolved
            return resolved
        return self._resolve_ui_asset_uncached(record, asset_path)

    def _resolve_ui_asset_uncached(
        self,
        record: PluginRecord,
        asset_path: str,
    ) -> tuple[Path, str] | None:
        try:
            source_root = record.candidate.source_dir.resolve()
            dist_root = (source_root / "ui" / "dist").resolve()
            if not dist_root.is_relative_to(source_root):
                return None
            resolved = resolve_safe_file(dist_root, asset_path)
            if resolved is None:
                return None
            return resolved, self._hash_asset_file(resolved)
        except (OSError, RuntimeError):
            return None

    def _hash_asset_file(self, resolved: Path) -> str:
        stat_result = resolved.stat()
        key = (stat_result.st_mtime_ns, stat_result.st_size)
        cached = self._asset_hash_cache.get(resolved)
        if cached is not None and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]
        hasher = hashlib.sha256()
        with resolved.open("rb") as handle:
            while chunk := handle.read(65536):
                hasher.update(chunk)
        digest = hasher.hexdigest()[:12]
        self._asset_hash_cache[resolved] = (key[0], key[1], digest)
        return digest

    def _build_frontend_view(self, record: PluginRecord) -> FrontendView:
        if (
            self._environment == "production"
            and record.manifest.id in self._production_frontend_views
        ):
            return self._production_frontend_views[record.manifest.id]
        return self._compute_frontend_view(record)

    def _compute_frontend_view(self, record: PluginRecord) -> FrontendView:
        frontend = record.manifest.frontend
        entry_url: str | None = None
        style_url: str | None = None
        if frontend.ui_mode == "esm":
            plugin_id = record.manifest.id
            entry_asset = self.resolve_ui_asset(plugin_id, "entry.js")
            if entry_asset is not None:
                entry_url = f"/api/v1/plugins/{plugin_id}/ui/entry.js?v={entry_asset[1]}"
            style_asset = self.resolve_ui_asset(plugin_id, "style.css")
            if style_asset is not None:
                style_url = f"/api/v1/plugins/{plugin_id}/ui/style.css?v={style_asset[1]}"
        return FrontendView(
            category=frontend.category,
            ui_mode=frontend.ui_mode,
            nav=list(frontend.nav),
            provides_themes=list(frontend.provides_themes),
            entry_url=entry_url,
            style_url=style_url,
        )

    def platform_status(self) -> PlatformStatusResponse:
        """Classify every record once from lifecycle and one health snapshot."""

        counts = {"running": 0, "degraded": 0, "stopped": 0, "error": 0}
        for record in self._records.values():
            if record.instance is None:
                counts["error"] += 1
                continue
            plugin = record.instance
            health = plugin.health()
            if plugin.state is PluginState.ERROR or health.status is HealthStatus.ERROR:
                counts["error"] += 1
            elif plugin.state is PluginState.RUNNING and health.status is HealthStatus.DEGRADED:
                counts["degraded"] += 1
            elif plugin.state is PluginState.RUNNING and health.status is HealthStatus.HEALTHY:
                counts["running"] += 1
            else:
                counts["stopped"] += 1

        total = len(self._records)
        status: Literal["healthy", "degraded"] = (
            "healthy"
            if counts["running"] == total and counts["degraded"] == counts["error"] == 0
            else "degraded"
        )
        return PlatformStatusResponse(
            status=status,
            version=__version__,
            plugins=PluginCounts(total=total, **counts),
        )

    def routers(self) -> tuple[tuple[str, APIRouter], ...]:
        """Return routers only for successfully loaded plugin instances."""

        routers: list[tuple[str, APIRouter]] = []
        for plugin_id, record in sorted(self._records.items()):
            if record.instance is not None and record.instance.router is not None:
                routers.append((plugin_id, record.instance.router))
        return tuple(routers)

    async def _start_plugin(self, plugin_id: str, deadline: float | None = None) -> None:
        plugin = self._get_runtime_plugin(plugin_id)
        if plugin.state is PluginState.RUNNING:
            return
        operation_deadline = (
            asyncio.get_running_loop().time() + self._operation_timeout_seconds
            if deadline is None
            else deadline
        )
        missing = self._missing_running_dependencies(plugin)
        if missing:
            raise PluginOperationError(
                f"dependencies are not running: {', '.join(sorted(missing))}"
            )

        try:
            settings = self._create_settings(plugin)
        except Exception:
            plugin.mark_error("settings_validation")
            raise PluginOperationError(f"plugin settings are invalid: {plugin_id}") from None
        context = PluginContext(
            plugin_id,
            self._services,
            self._events,
            plugin.manifest.capabilities,
            settings,
            dependencies=tuple(dependency.id for dependency in plugin.manifest.dependencies),
        )
        try:
            async with asyncio.timeout(self._remaining_seconds(operation_deadline)):
                await self._initialize_for_start(plugin_id, plugin, context)
                await self._start_initialized(plugin_id, plugin)
        except TimeoutError as exc:
            await self._cleanup_interrupted_start(plugin, operation_deadline, "startup_timeout")
            raise PluginOperationTimeoutError(f"plugin startup timed out: {plugin_id}") from exc
        except asyncio.CancelledError:
            await self._cleanup_interrupted_start(plugin, operation_deadline, "startup_cancelled")
            raise

    async def _cleanup_interrupted_start(
        self, plugin: BasePlugin, deadline: float, reason: str
    ) -> None:
        try:
            async with asyncio.timeout(self._remaining_seconds(deadline)):
                succeeded = await plugin.stop()
        except TimeoutError:
            plugin.mark_error("cleanup_timeout")
        else:
            plugin.mark_error(reason if succeeded else "cleanup_failed")

    @staticmethod
    def _remaining_seconds(deadline: float) -> float:
        return max(0.0, deadline - asyncio.get_running_loop().time())

    async def _acquire_operation_lock(self, deadline: float) -> None:
        async with asyncio.timeout(self._remaining_seconds(deadline)):
            await self._operation_lock.acquire()

    async def _initialize_for_start(
        self,
        plugin_id: str,
        plugin: BasePlugin,
        context: PluginContext,
    ) -> None:
        if plugin.state is PluginState.INITIALIZED:
            return
        if not await plugin.initialize(context):
            details = plugin.health().details
            reason = details.get("reason") if details else None
            await plugin.stop()
            plugin.mark_error(reason if isinstance(reason, str) else "initialize_failed")
            raise PluginOperationError(f"plugin initialize failed: {plugin_id}")
        missing_capabilities = context.missing_capabilities()
        if not missing_capabilities:
            return
        await plugin.stop()
        plugin.mark_error("capability_contract")
        joined = ", ".join(missing_capabilities)
        raise PluginOperationError(
            f"plugin did not register declared capabilities: {plugin_id}: {joined}"
        )

    @staticmethod
    async def _start_initialized(plugin_id: str, plugin: BasePlugin) -> None:
        if await plugin.start():
            return
        details = plugin.health().details
        failure_reason = details.get("reason") if details else None
        await plugin.stop()
        plugin.mark_error(failure_reason if isinstance(failure_reason, str) else "start_failed")
        raise PluginOperationError(f"plugin start failed: {plugin_id}")

    @staticmethod
    def _create_settings(plugin: BasePlugin) -> PluginSettings | None:
        settings_class = plugin.settings_class
        if settings_class is None:
            return None
        return load_plugin_settings(settings_class, plugin.manifest.id)

    def _missing_running_dependencies(self, plugin: BasePlugin) -> list[str]:
        missing: list[str] = []
        for dependency in plugin.manifest.dependencies:
            if dependency.optional:
                continue
            provider = self._get_record(dependency.id).instance
            if provider is None or provider.state is not PluginState.RUNNING:
                missing.append(dependency.id)
        return missing

    def _available_actions(
        self,
        plugin_id: str,
        record: PluginRecord,
        *,
        role: ManagementRole = "admin",
    ) -> tuple[PluginAction, ...]:
        if role != "admin":
            return ()
        plugin = record.instance
        if (
            plugin is None
            or self._active_dependents(plugin_id)
            or self._missing_running_dependencies(plugin)
        ):
            return ()
        if plugin.state is PluginState.RUNNING:
            return (PluginAction.STOP, PluginAction.RESTART)
        return (PluginAction.START,)

    @staticmethod
    def _validate_capability_ownership(manifests: Iterable[PluginManifest]) -> None:
        owners: dict[str, str] = {}
        for manifest in manifests:
            for capability in manifest.capabilities:
                previous_owner = owners.get(capability)
                if previous_owner is not None:
                    raise PluginOperationError(
                        "capability has multiple owners: "
                        f"{capability}: {previous_owner}, {manifest.id}"
                    )
                owners[capability] = manifest.id

    @classmethod
    def _iter_route_matchers(
        cls,
        routes: Iterable[object],
        prefix: str = "",
    ) -> Iterable[tuple[str | None, re.Pattern[str] | None]]:
        for route in routes:
            raw_path = getattr(route, "path", None)
            full_path = f"{prefix}{raw_path}" if isinstance(raw_path, str) else None
            if prefix and full_path is not None:
                compiled: re.Pattern[str] | None = compile_path(full_path)[0]
            else:
                raw_regex = getattr(route, "path_regex", None)
                compiled = raw_regex if isinstance(raw_regex, re.Pattern) else None
            yield full_path, compiled
            nested_routes = getattr(route, "routes", None)
            if nested_routes is not None:
                nested_prefix = (full_path or prefix).rstrip("/")
                yield from cls._iter_route_matchers(nested_routes, nested_prefix)

    @classmethod
    def _has_reserved_route(cls, router: APIRouter | None) -> bool:
        if router is None:
            return False
        reserved_variants = (
            *(
                path
                for reserved_path in RESERVED_PLUGIN_PATHS
                for path in (reserved_path, f"{reserved_path}/")
            ),
            *(
                path
                for prefix in RESERVED_PLUGIN_PREFIXES
                for path in (prefix, f"{prefix}/", f"{prefix}/entry.js", f"{prefix}/x/y")
            ),
        )
        for route_path, path_regex in cls._iter_route_matchers(router.routes):
            if route_path is not None and any(
                route_path == prefix or route_path.startswith(f"{prefix}/")
                for prefix in RESERVED_PLUGIN_PREFIXES
            ):
                return True
            if path_regex is not None and any(
                path_regex.fullmatch(path) is not None for path in reserved_variants
            ):
                return True
        return False

    def _active_dependents(self, plugin_id: str) -> list[str]:
        return sorted(
            record.manifest.id
            for record in self._records.values()
            if record.instance is not None
            and any(
                dependency.id == plugin_id and not dependency.optional
                for dependency in record.manifest.dependencies
            )
            and record.instance.state is PluginState.RUNNING
        )

    def _get_record(self, plugin_id: str) -> PluginRecord:
        try:
            return self._records[plugin_id]
        except KeyError as exc:
            raise PluginNotFoundError(f"plugin not found: {plugin_id}") from exc

    def _get_runtime_plugin(self, plugin_id: str) -> BasePlugin:
        record = self._get_record(plugin_id)
        if record.instance is None:
            raise PluginOperationError(
                f"plugin is unavailable: {plugin_id}: {record.error_reason or 'load_error'}"
            )
        return record.instance
