"""Zero-frontend schema-driven Python runbook engine."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import (
    Annotated,
    Any,
    Literal,
    Protocol,
    TypeVar,
    cast,
    get_type_hints,
    runtime_checkable,
)

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError

from reliaforge.auth import ManagementPrincipal, ManagementRole, current_principal, has_minimum_role
from reliaforge.plugins.context import RuntimeInterface
from reliaforge.plugins.contract import BasePlugin, PluginState

ACTION_ID_PATTERN = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
_TARGET_FIELD_CANDIDATES = (
    "target",
    "namespace",
    "region",
    "resource",
    "service",
    "name",
    "host",
    "id",
)
_ANY_ADAPTER: TypeAdapter[Any] = TypeAdapter(Any)
_JSON_VALUE_ADAPTER: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)

RunbookRisk = Literal["safe", "reversible", "sensitive", "destructive"]
RunbookLogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
RunbookRunStatus = Literal["running", "succeeded", "failed"]


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _utc_after_iso(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class RunbookLogEntry(BaseModel):
    """One structured log line captured during runbook execution."""

    model_config = ConfigDict(extra="forbid")

    timestamp: str
    level: RunbookLogLevel = "INFO"
    message: str


class RunbookActionSpec(BaseModel):
    """Public metadata and JSON Schema describing one runbook action."""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    title_zh: str = ""
    description: str = ""
    description_zh: str = ""
    risk: RunbookRisk = "reversible"
    minimum_role: ManagementRole = "operator"
    confirm: bool = True
    parameters_schema: dict[str, JsonValue]


class RunbookRecentRun(BaseModel):
    """Compact summary item included in the runbook specification payload."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    action_id: str
    actor: str
    status: RunbookRunStatus
    started_at: str
    finished_at: str | None = None
    summary: str


class RunbookSpecResponse(BaseModel):
    """Complete runbook metadata, actions, and recent execution history."""

    model_config = ConfigDict(extra="forbid")

    plugin_id: str
    title: str
    title_zh: str = ""
    description: str = ""
    description_zh: str = ""
    actions: list[RunbookActionSpec]
    recent_runs: list[RunbookRecentRun]


class RunbookPreviewRequest(BaseModel):
    """Parameters submitted to preview an action before confirmation."""

    model_config = ConfigDict(extra="forbid")

    params: dict[str, JsonValue] = Field(default_factory=dict)


class RunbookPreviewResponse(BaseModel):
    """Single-use confirmation token and summary returned by action preview."""

    model_config = ConfigDict(extra="forbid")

    token: str
    action_id: str
    target: str
    risk: RunbookRisk
    summary: str
    warnings: list[str]
    expires_at: str


class RunbookExecuteRequest(BaseModel):
    """Single-use confirmation token submitted to execute a previewed action."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=256)


class RunbookExecuteResponse(BaseModel):
    """Outcome, captured logs, and structured result from executing an action."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    audit_id: str | None = None
    action_id: str
    status: RunbookRunStatus
    summary: str
    logs: list[RunbookLogEntry]
    result: JsonValue = None


class RunbookRunDetailResponse(BaseModel):
    """Detailed execution record for one past or active runbook run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    audit_id: str | None = None
    action_id: str
    actor: str
    target: str
    risk: RunbookRisk
    status: RunbookRunStatus
    started_at: str
    finished_at: str | None = None
    summary: str
    logs: list[RunbookLogEntry]
    result: JsonValue = None


class RunbookPreviewDetails(BaseModel):
    """Custom target, summary, and warnings returned by a preview builder."""

    model_config = ConfigDict(extra="forbid")

    target: str
    summary: str
    warnings: list[str] = Field(default_factory=list)


@runtime_checkable
class RunbookAuditRecorder(Protocol):
    """Caller-owned optional audit recorder protocol."""

    async def record(self, entry: dict[str, JsonValue]) -> object: ...


@runtime_checkable
class RunbookAuditReader(Protocol):
    """Caller-owned optional audit query protocol."""

    async def query(
        self,
        *,
        plugin_id: str | None = None,
        actor: str | None = None,
        outcome: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[object]: ...


class _EmptyRunbookParams(BaseModel):
    """Empty parameter schema used when an action accepts only RunbookContext."""

    model_config = ConfigDict(extra="forbid")


class RunbookContext:
    """Execution context injected into every runbook action handler."""

    def __init__(
        self,
        plugin: BasePlugin,
        actor: str,
        role: ManagementRole,
        run_id: str,
        action_id: str,
        *,
        max_logs: int = 500,
        on_log: Callable[[RunbookLogEntry], None] | None = None,
    ) -> None:
        self.plugin = plugin
        self.actor = actor
        self.role = role
        self.run_id = run_id
        self.action_id = action_id
        self._logs: deque[RunbookLogEntry] = deque(maxlen=max_logs)
        self._on_log = on_log

    def log(self, message: str, level: RunbookLogLevel = "INFO") -> None:
        """Append a bounded log entry and publish it to live SSE subscribers."""

        entry = RunbookLogEntry(
            timestamp=_utc_now_iso(),
            level=level,
            message=message,
        )
        self._logs.append(entry)
        if self._on_log is not None:
            self._on_log(entry)


PreviewResult = RunbookPreviewDetails | Mapping[str, object]
PreviewBuilder = Callable[..., PreviewResult | Awaitable[PreviewResult]]
ActionHandler = Callable[..., Awaitable[object]]
CallMode = Literal["ctx_only", "params_then_ctx", "ctx_then_params"]


@dataclass(frozen=True)
class _RegisteredAction:
    spec: RunbookActionSpec
    handler: ActionHandler
    params_model: type[BaseModel]
    call_mode: CallMode
    preview_builder: PreviewBuilder | None


def _has_secret_marker(node: object) -> bool:
    return isinstance(node, dict) and (
        node.get("format") == "password" or node.get("writeOnly") is True
    )


def _is_secret_schema_node(node: Mapping[object, object]) -> bool:
    if _has_secret_marker(node) or _has_secret_marker(node.get("items")):
        return True
    for key in ("anyOf", "oneOf"):
        variants = node.get(key)
        if isinstance(variants, list) and any(_has_secret_marker(item) for item in variants):
            return True
    return False


def _strip_secret_defaults(node: object) -> None:
    if isinstance(node, dict):
        if _is_secret_schema_node(node):
            node.pop("default", None)
        for value in node.values():
            _strip_secret_defaults(value)
    elif isinstance(node, list):
        for value in node:
            _strip_secret_defaults(value)


def _public_parameters_schema(model: type[BaseModel]) -> dict[str, JsonValue]:
    if model is _EmptyRunbookParams:
        return {"type": "object", "properties": {}, "additionalProperties": False}
    schema = deepcopy(model.model_json_schema())
    _strip_secret_defaults(schema)
    return cast(dict[str, JsonValue], schema)


def _caller_locals_namespace() -> dict[str, object]:
    namespace: dict[str, object] = {"RunbookContext": RunbookContext}
    frame = inspect.currentframe()
    try:
        frames: list[dict[str, object]] = []
        cursor = frame.f_back if frame is not None else None
        depth = 0
        while cursor is not None and depth < 8:
            frames.append(dict(cursor.f_locals))
            cursor = cursor.f_back
            depth += 1
        for local_map in reversed(frames):
            namespace.update(local_map)
    finally:
        del frame
    return namespace


def _safe_type_hints(callable_obj: object) -> dict[str, object]:
    try:
        return get_type_hints(callable_obj)
    except (NameError, TypeError):
        try:
            return get_type_hints(callable_obj, localns=_caller_locals_namespace())
        except (NameError, TypeError):
            raw = getattr(callable_obj, "__annotations__", {})
            return dict(raw) if isinstance(raw, Mapping) else {}


def _is_basemodel_subclass(candidate: object) -> bool:
    return isinstance(candidate, type) and issubclass(candidate, BaseModel)


def _resolve_handler_binding(
    handler: ActionHandler,
    explicit_model: type[BaseModel] | None,
) -> tuple[type[BaseModel], CallMode]:
    if explicit_model is not None and not _is_basemodel_subclass(explicit_model):
        raise TypeError("params_model must be a Pydantic BaseModel subclass")

    params = list(inspect.signature(handler).parameters.values())
    hints = _safe_type_hints(handler)

    if len(params) == 1:
        hint0 = hints.get(params[0].name)
        if _is_basemodel_subclass(hint0):
            raise TypeError("runbook action handler must accept RunbookContext")
        return (explicit_model or _EmptyRunbookParams), "ctx_only"

    if len(params) != 2:
        raise TypeError("runbook action handler must accept (ctx) or (params, ctx)")

    hint0 = hints.get(params[0].name)
    hint1 = hints.get(params[1].name)
    if _is_basemodel_subclass(hint0):
        model0 = explicit_model or cast(type[BaseModel], hint0)
        return model0, "params_then_ctx"
    if _is_basemodel_subclass(hint1):
        model1 = explicit_model or cast(type[BaseModel], hint1)
        return model1, "ctx_then_params"
    if explicit_model is not None:
        if hint0 is RunbookContext or params[0].name in {"ctx", "context"}:
            return explicit_model, "ctx_then_params"
        return explicit_model, "params_then_ctx"
    raise TypeError("runbook action handler must annotate a Pydantic BaseModel parameter")


class RunbookRegistry:
    """Declarative registry of schema-driven runbook actions."""

    def __init__(
        self,
        *,
        title: str = "",
        title_zh: str = "",
        description: str = "",
        description_zh: str = "",
        token_ttl_seconds: float = 120.0,
        max_pending_tokens: int = 256,
        max_runs: int = 100,
        max_logs_per_run: int = 500,
        action_timeout_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if token_ttl_seconds <= 0:
            raise ValueError("token_ttl_seconds must be positive")
        if max_pending_tokens < 1:
            raise ValueError("max_pending_tokens must be at least 1")
        if max_runs < 1:
            raise ValueError("max_runs must be at least 1")
        if max_logs_per_run < 1:
            raise ValueError("max_logs_per_run must be at least 1")
        if action_timeout_seconds <= 0:
            raise ValueError("action_timeout_seconds must be positive")

        self.title = title
        self.title_zh = title_zh
        self.description = description
        self.description_zh = description_zh
        self.token_ttl_seconds = token_ttl_seconds
        self.max_pending_tokens = max_pending_tokens
        self.max_runs = max_runs
        self.max_logs_per_run = max_logs_per_run
        self.action_timeout_seconds = action_timeout_seconds
        self._clock = clock or time.monotonic
        self._actions: dict[str, _RegisteredAction] = {}

    def action(
        self,
        id: str,
        title: str,
        title_zh: str = "",
        description: str = "",
        description_zh: str = "",
        risk: RunbookRisk = "reversible",
        minimum_role: ManagementRole = "operator",
        confirm: bool = True,
        *,
        params_model: type[BaseModel] | None = None,
        preview_builder: PreviewBuilder | None = None,
    ) -> Callable[[ActionHandler], ActionHandler]:
        """Register an async runbook action and derive its JSON Schema."""

        action_id = id
        if not ACTION_ID_PATTERN.fullmatch(action_id):
            raise ValueError(f"invalid runbook action id: {action_id}")
        if action_id in self._actions:
            raise ValueError(f"duplicate runbook action id: {action_id}")

        def _decorator(handler: ActionHandler) -> ActionHandler:
            if action_id in self._actions:
                raise ValueError(f"duplicate runbook action id: {action_id}")
            if not inspect.iscoroutinefunction(handler):
                raise TypeError("runbook action handler must be an async function")
            resolved_model, call_mode = _resolve_handler_binding(handler, params_model)
            spec = RunbookActionSpec(
                id=action_id,
                title=title,
                title_zh=title_zh,
                description=description,
                description_zh=description_zh,
                risk=risk,
                minimum_role=minimum_role,
                confirm=confirm,
                parameters_schema=_public_parameters_schema(resolved_model),
            )
            self._actions[action_id] = _RegisteredAction(
                spec=spec,
                handler=handler,
                params_model=resolved_model,
                call_mode=call_mode,
                preview_builder=preview_builder,
            )
            return handler

        return _decorator

    def get_action(self, action_id: str) -> _RegisteredAction | None:
        return self._actions.get(action_id)

    def list_specs(self) -> list[RunbookActionSpec]:
        return [entry.spec for entry in self._actions.values()]


@dataclass(frozen=True)
class _PendingToken:
    token: str
    action_id: str
    actor: str
    params: BaseModel
    target: str
    risk: RunbookRisk
    expires_at_monotonic: float
    expires_at_iso: str


@dataclass
class _RunState:
    run_id: str
    action_id: str
    actor: str
    target: str
    risk: RunbookRisk
    started_at: str
    max_logs: int
    status: RunbookRunStatus = "running"
    finished_at: str | None = None
    summary: str = "Running"
    audit_id: str | None = None
    result: JsonValue = None
    logs: deque[RunbookLogEntry] = field(init=False)
    subscribers: set[asyncio.Queue[RunbookLogEntry | None]] = field(default_factory=set)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.logs = deque(maxlen=self.max_logs)

    def append_log(self, entry: RunbookLogEntry) -> None:
        self.logs.append(entry)
        for queue in tuple(self.subscribers):
            _enqueue_drop_oldest(queue, entry)

    def finish(self) -> None:
        if self.done_event.is_set():
            return
        self.done_event.set()
        for queue in tuple(self.subscribers):
            _enqueue_drop_oldest(queue, None)

    def to_recent(self) -> RunbookRecentRun:
        return RunbookRecentRun(
            run_id=self.run_id,
            action_id=self.action_id,
            actor=self.actor,
            status=self.status,
            started_at=self.started_at,
            finished_at=self.finished_at,
            summary=self.summary,
        )

    def to_detail(self) -> RunbookRunDetailResponse:
        return RunbookRunDetailResponse(
            run_id=self.run_id,
            audit_id=self.audit_id,
            action_id=self.action_id,
            actor=self.actor,
            target=self.target,
            risk=self.risk,
            status=self.status,
            started_at=self.started_at,
            finished_at=self.finished_at,
            summary=self.summary,
            logs=list(self.logs),
            result=self.result,
        )

    def done_payload_json(self) -> str:
        payload = {
            "run_id": self.run_id,
            "audit_id": self.audit_id,
            "action_id": self.action_id,
            "status": self.status,
            "summary": self.summary,
            "finished_at": self.finished_at,
            "result": self.result,
        }
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _enqueue_drop_oldest(
    queue: asyncio.Queue[RunbookLogEntry | None],
    item: RunbookLogEntry | None,
) -> None:
    if queue.full():
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(item)


class _RunbookRuntime:
    """Process-local, per-router mutable state for tokens, runs, and SSE queues."""

    def __init__(self, registry: RunbookRegistry) -> None:
        self._registry = registry
        self._tokens: dict[str, _PendingToken] = {}
        self._runs: dict[str, _RunState] = {}

    def prune_expired_tokens(self) -> None:
        now = self._registry._clock()
        expired = [
            token for token, record in self._tokens.items() if now >= record.expires_at_monotonic
        ]
        for token in expired:
            del self._tokens[token]

    def issue_token(
        self,
        *,
        action_id: str,
        actor: str,
        params: BaseModel,
        target: str,
        risk: RunbookRisk,
    ) -> _PendingToken:
        self.prune_expired_tokens()
        while len(self._tokens) >= self._registry.max_pending_tokens:
            oldest = next(iter(self._tokens))
            del self._tokens[oldest]

        token = secrets.token_urlsafe(24)
        pending = _PendingToken(
            token=token,
            action_id=action_id,
            actor=actor,
            params=params,
            target=target,
            risk=risk,
            expires_at_monotonic=self._registry._clock() + self._registry.token_ttl_seconds,
            expires_at_iso=_utc_after_iso(self._registry.token_ttl_seconds),
        )
        self._tokens[token] = pending
        return pending

    def peek_token(self, token: str) -> _PendingToken | None:
        return self._tokens.get(token)

    def pop_token(self, token: str) -> _PendingToken | None:
        return self._tokens.pop(token, None)

    def is_expired(self, pending: _PendingToken) -> bool:
        return self._registry._clock() >= pending.expires_at_monotonic

    def add_run(self, run_state: _RunState) -> None:
        while len(self._runs) >= self._registry.max_runs:
            evict_id = next(
                (rid for rid, item in self._runs.items() if item.done_event.is_set()),
                next(iter(self._runs)),
            )
            del self._runs[evict_id]
        self._runs[run_state.run_id] = run_state

    def get_run(self, run_id: str) -> _RunState | None:
        return self._runs.get(run_id)

    def list_recent_runs(self) -> list[RunbookRecentRun]:
        return [item.to_recent() for item in reversed(list(self._runs.values()))]


def _default_target(plugin: BasePlugin, action_id: str, params: BaseModel) -> str:
    data = params.model_dump(mode="python")
    for key in _TARGET_FIELD_CANDIDATES:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:256]
    return f"{plugin.manifest.id}:{action_id}"[:256]


def _default_warnings(risk: RunbookRisk) -> list[str]:
    if risk == "destructive":
        return ["This action is destructive and cannot be automatically undone."]
    if risk == "sensitive":
        return ["This action updates sensitive runtime state."]
    return []


async def _invoke_preview_builder(
    builder: PreviewBuilder,
    plugin: BasePlugin,
    params: BaseModel,
) -> object:
    parameters = list(inspect.signature(builder).parameters.values())
    hints = _safe_type_hints(builder)
    if not parameters:
        result = builder()
    elif len(parameters) == 1:
        param0 = parameters[0]
        hint0 = hints.get(param0.name)
        is_plugin = param0.name == "plugin" or (
            isinstance(hint0, type) and issubclass(hint0, BasePlugin)
        )
        result = builder(plugin if is_plugin else params)
    else:
        param0 = parameters[0]
        hint0 = hints.get(param0.name)
        is_plugin_first = param0.name == "plugin" or (
            isinstance(hint0, type) and issubclass(hint0, BasePlugin)
        )
        result = builder(plugin, params) if is_plugin_first else builder(params, plugin)
    if inspect.isawaitable(result):
        return await result
    return result


async def _resolve_preview_details(
    action: _RegisteredAction,
    plugin: BasePlugin,
    params: BaseModel,
) -> RunbookPreviewDetails:
    if action.preview_builder is None:
        target = _default_target(plugin, action.spec.id, params)
        return RunbookPreviewDetails(
            target=target,
            summary=f"{action.spec.title} ({target})",
            warnings=_default_warnings(action.spec.risk),
        )
    raw = await _invoke_preview_builder(action.preview_builder, plugin, params)
    if isinstance(raw, RunbookPreviewDetails):
        return raw
    return RunbookPreviewDetails.model_validate(raw)


def _sanitize_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for err in exc.errors(include_input=False):
        cleaned: dict[str, Any] = {
            "type": err["type"],
            "loc": ("body", "params", *err["loc"]),
            "msg": err["msg"],
        }
        if "ctx" in err:
            cleaned["ctx"] = {
                key: value if isinstance(value, str | int | float | bool) else str(value)
                for key, value in err["ctx"].items()
            }
        sanitized.append(cleaned)
    return sanitized


def _coerce_json_result(raw: object) -> JsonValue:
    if raw is None:
        return None
    if isinstance(raw, BaseModel):
        return cast(JsonValue, raw.model_dump(mode="json"))
    dumped = _ANY_ADAPTER.dump_python(raw, mode="json")
    return _JSON_VALUE_ADAPTER.validate_python(dumped)


def _extract_summary(action: _RegisteredAction, result_json: JsonValue) -> str:
    if isinstance(result_json, dict):
        custom = result_json.get("summary")
        if isinstance(custom, str) and custom.strip():
            return custom.strip()[:300]
    return f"{action.spec.title} completed"


async def _invoke_action_handler(
    action: _RegisteredAction,
    params: BaseModel,
    ctx: RunbookContext,
) -> object:
    if action.call_mode == "ctx_only":
        return await action.handler(ctx)
    if action.call_mode == "params_then_ctx":
        return await action.handler(params, ctx)
    return await action.handler(ctx, params)


_AuditServiceT = TypeVar("_AuditServiceT")
_VALID_RUNBOOK_RISKS: frozenset[str] = frozenset({"safe", "reversible", "sensitive", "destructive"})


def _resolve_audit_service(
    plugin: BasePlugin,
    interface: RuntimeInterface[_AuditServiceT],
) -> _AuditServiceT | None:
    context = plugin.context
    if context is None:
        return None
    for service_name in ("ops_audit.recorder", "ops.audit"):
        try:
            service = context.try_get_service(service_name, interface)
        except (LookupError, RuntimeError, TypeError):
            continue
        if service is not None:
            return service
    return None


def _resolve_audit_recorder(plugin: BasePlugin) -> RunbookAuditRecorder | None:
    return _resolve_audit_service(plugin, RunbookAuditRecorder)


def _resolve_audit_reader(plugin: BasePlugin) -> RunbookAuditReader | None:
    return _resolve_audit_service(plugin, RunbookAuditReader)


def _entry_field(entry: object, name: str, default: object = None) -> object:
    if isinstance(entry, Mapping):
        return entry.get(name, default)
    return getattr(entry, name, default)


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _format_audit_timestamp(raw_timestamp: object) -> str:
    if isinstance(raw_timestamp, datetime):
        dt = raw_timestamp
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return _non_empty_str(raw_timestamp) or ""


def _normalize_risk(raw_risk: object) -> RunbookRisk:
    candidate = getattr(raw_risk, "value", raw_risk)
    normalized = _non_empty_str(candidate)
    if normalized is not None:
        lowered = normalized.lower()
        if lowered in _VALID_RUNBOOK_RISKS:
            return cast(RunbookRisk, lowered)
    return "reversible"


def _timestamp_sort_key(started_at: str) -> tuple[int, float, str]:
    if started_at:
        with contextlib.suppress(ValueError):
            parsed = datetime.fromisoformat(started_at)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return (1, parsed.timestamp(), "")
    return (0, 0.0, started_at)


def _audit_entry_to_detail(plugin_id: str, entry: object) -> RunbookRunDetailResponse | None:
    action_id = _non_empty_str(_entry_field(entry, "action"))
    if action_id is None:
        return None
    raw_meta = _entry_field(entry, "metadata")
    metadata = raw_meta if isinstance(raw_meta, Mapping) else {}
    audit_id = _non_empty_str(_entry_field(entry, "id"))
    run_id = _non_empty_str(metadata.get("run_id")) or audit_id
    if run_id is None:
        return None
    target = _non_empty_str(_entry_field(entry, "target")) or f"{plugin_id}:{action_id}"
    timestamp = _format_audit_timestamp(_entry_field(entry, "timestamp"))
    summary = _non_empty_str(_entry_field(entry, "reason")) or f"{action_id} ({target})"
    outcome = _entry_field(entry, "outcome")
    return RunbookRunDetailResponse(
        run_id=run_id,
        audit_id=audit_id,
        action_id=action_id,
        actor=_non_empty_str(_entry_field(entry, "actor")) or "unknown",
        target=target,
        risk=_normalize_risk(_entry_field(entry, "risk")),
        status="succeeded" if outcome == "succeeded" else "failed",
        started_at=timestamp,
        finished_at=timestamp,
        summary=summary,
        logs=[],
        result=None,
    )


def _detail_to_recent(detail: RunbookRunDetailResponse) -> RunbookRecentRun:
    return RunbookRecentRun(
        run_id=detail.run_id,
        action_id=detail.action_id,
        actor=detail.actor,
        status=detail.status,
        started_at=detail.started_at,
        finished_at=detail.finished_at,
        summary=detail.summary,
    )


async def _query_audit_entries(
    plugin: BasePlugin,
    *,
    limit: int,
    failure_context: str,
) -> Sequence[object]:
    reader = _resolve_audit_reader(plugin)
    if reader is None:
        return ()
    try:
        entries = await reader.query(plugin_id=plugin.manifest.id, limit=limit)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        plugin.logger.warning(
            "runbook audit %s failed plugin=%s (%s)",
            failure_context,
            plugin.manifest.id,
            type(exc).__name__,
        )
        return ()
    return entries or ()


async def _list_hydrated_recent_runs(
    plugin: BasePlugin,
    registry: RunbookRegistry,
    runtime: _RunbookRuntime,
) -> list[RunbookRecentRun]:
    in_memory = runtime.list_recent_runs()
    entries = await _query_audit_entries(
        plugin,
        limit=registry.max_runs,
        failure_context="hydration",
    )
    if not entries:
        return in_memory
    merged: dict[str, RunbookRecentRun] = {item.run_id: item for item in in_memory}
    for entry in entries:
        detail = _audit_entry_to_detail(plugin.manifest.id, entry)
        if detail is None or detail.run_id in merged:
            continue
        merged[detail.run_id] = _detail_to_recent(detail)
    ordered = sorted(
        merged.values(),
        key=lambda item: _timestamp_sort_key(item.started_at),
        reverse=True,
    )
    return ordered[: registry.max_runs]


async def _resolve_run_detail(
    plugin: BasePlugin,
    registry: RunbookRegistry,
    runtime: _RunbookRuntime,
    run_id: str,
) -> RunbookRunDetailResponse:
    run_state = runtime.get_run(run_id)
    if run_state is not None:
        return run_state.to_detail()
    entries = await _query_audit_entries(
        plugin,
        limit=max(registry.max_runs, 100),
        failure_context="lookup",
    )
    for entry in entries:
        detail = _audit_entry_to_detail(plugin.manifest.id, entry)
        if detail is not None and (detail.run_id == run_id or detail.audit_id == run_id):
            return detail
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Runbook run not found: {run_id}",
    )


def _extract_audit_id(recorded: object) -> str | None:
    candidate: object = None
    if isinstance(recorded, Mapping):
        candidate = recorded.get("id") or recorded.get("audit_id")
    else:
        candidate = getattr(recorded, "id", None) or getattr(recorded, "audit_id", None)
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    return None


async def _record_run_audit(
    plugin: BasePlugin,
    run_state: _RunState,
    role: ManagementRole,
) -> str | None:
    recorder = _resolve_audit_recorder(plugin)
    if recorder is None:
        return None
    payload: dict[str, JsonValue] = {
        "plugin_id": plugin.manifest.id,
        "actor": run_state.actor,
        "action": run_state.action_id,
        "target": run_state.target,
        "risk": run_state.risk,
        "outcome": "succeeded" if run_state.status == "succeeded" else "failed",
        "reason": run_state.summary[:500],
        "metadata": {
            "run_id": run_state.run_id,
            "role": role,
            "log_count": len(run_state.logs),
        },
    }
    try:
        recorded = await recorder.record(payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        plugin.logger.warning(
            "runbook audit recording failed plugin=%s action=%s (%s)",
            plugin.manifest.id,
            run_state.action_id,
            type(exc).__name__,
        )
        return None
    return _extract_audit_id(recorded)


def _format_sse_frame(event_name: str, data_json: str) -> str:
    lines = [f"event: {event_name}"]
    for line in data_json.splitlines() or ["{}"]:
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


async def _cancel_pending_get(task: asyncio.Task[RunbookLogEntry | None] | None) -> None:
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _require_action(registry: RunbookRegistry, action_id: str) -> _RegisteredAction:
    action = registry.get_action(action_id)
    if action is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown runbook action: {action_id}",
        )
    return action


def _enforce_action_role(principal: ManagementPrincipal, action: _RegisteredAction) -> None:
    if not has_minimum_role(principal.role, action.spec.minimum_role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Insufficient role: requires {action.spec.minimum_role}",
        )


def _consume_execution_token(
    runtime: _RunbookRuntime,
    token: str,
    action_id: str,
    actor: str,
) -> _PendingToken:
    pending = runtime.peek_token(token)
    if pending is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Confirmation token is invalid or has already been used",
        )
    if runtime.is_expired(pending):
        runtime.pop_token(token)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Confirmation token has expired",
        )
    if pending.actor != actor:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Confirmation token belongs to another operator",
        )
    if pending.action_id != action_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Confirmation token does not match requested action",
        )
    consumed = runtime.pop_token(token)
    if consumed is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Confirmation token is invalid or has already been used",
        )
    return consumed


async def _execute_run_state(
    plugin: BasePlugin,
    registry: RunbookRegistry,
    action: _RegisteredAction,
    consumed: _PendingToken,
    principal: ManagementPrincipal,
    run_state: _RunState,
) -> None:
    ctx = RunbookContext(
        plugin,
        principal.identity,
        principal.role,
        run_state.run_id,
        action.spec.id,
        max_logs=registry.max_logs_per_run,
        on_log=run_state.append_log,
    )
    try:
        try:
            async with asyncio.timeout(registry.action_timeout_seconds):
                raw_result = await _invoke_action_handler(action, consumed.params, ctx)
            result_json = _coerce_json_result(raw_result)
        except asyncio.CancelledError:
            run_state.status = "failed"
            run_state.summary = "Action cancelled"
            run_state.finished_at = _utc_now_iso()
            raise
        except (TimeoutError, Exception) as exc:
            plugin.logger.error(
                "runbook action failed plugin=%s action=%s (%s)",
                plugin.manifest.id,
                action.spec.id,
                type(exc).__name__,
            )
            run_state.status = "failed"
            run_state.summary = f"Action failed ({type(exc).__name__})"
            run_state.result = None
            run_state.finished_at = _utc_now_iso()
        else:
            run_state.status = "succeeded"
            run_state.result = result_json
            run_state.summary = _extract_summary(action, result_json)
            run_state.finished_at = _utc_now_iso()
        run_state.audit_id = await _record_run_audit(plugin, run_state, principal.role)
    finally:
        run_state.finish()


async def _stream_run_logs(
    request: Request,
    run_state: _RunState,
    *,
    max_logs_per_run: int,
    ping_interval: float,
) -> Any:
    existing_logs = list(run_state.logs)
    already_done = run_state.done_event.is_set()
    queue: asyncio.Queue[RunbookLogEntry | None] | None = None
    if not already_done:
        queue = asyncio.Queue(maxsize=max(max_logs_per_run * 2, 1024))
        run_state.subscribers.add(queue)

    pending_next: asyncio.Task[RunbookLogEntry | None] | None = None
    loop = asyncio.get_running_loop()
    last_emit = loop.time()
    try:
        for entry in existing_logs:
            yield _format_sse_frame("log", entry.model_dump_json())
        if already_done or queue is None:
            yield _format_sse_frame("done", run_state.done_payload_json())
            return

        while not await request.is_disconnected():
            if pending_next is None:
                pending_next = asyncio.create_task(queue.get())
            remaining = max(0.005, ping_interval - (loop.time() - last_emit))
            wait_step = min(0.25, remaining)
            done, _ = await asyncio.wait({pending_next}, timeout=wait_step)
            if pending_next in done:
                item = pending_next.result()
                pending_next = None
                if item is None:
                    yield _format_sse_frame("done", run_state.done_payload_json())
                    break
                yield _format_sse_frame("log", item.model_dump_json())
                last_emit = loop.time()
                continue
            if loop.time() - last_emit >= ping_interval:
                yield ": ping\n\n"
                last_emit = loop.time()
    finally:
        await _cancel_pending_get(pending_next)
        if queue is not None:
            run_state.subscribers.discard(queue)


async def _handle_preview_request(
    plugin: BasePlugin,
    registry: RunbookRegistry,
    runtime: _RunbookRuntime,
    action_id: str,
    body: RunbookPreviewRequest,
    principal: ManagementPrincipal,
) -> RunbookPreviewResponse:
    action = _require_action(registry, action_id)
    _enforce_action_role(principal, action)
    try:
        validated_params = action.params_model.model_validate(body.params)
    except ValidationError as exc:
        raise RequestValidationError(_sanitize_validation_errors(exc)) from exc
    try:
        details = await _resolve_preview_details(action, plugin, validated_params)
    except HTTPException:
        raise
    except Exception as exc:
        plugin.logger.error(
            "runbook preview failed plugin=%s action=%s (%s)",
            plugin.manifest.id,
            action.spec.id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        ) from exc

    pending = runtime.issue_token(
        action_id=action.spec.id,
        actor=principal.identity,
        params=validated_params,
        target=details.target,
        risk=action.spec.risk,
    )
    return RunbookPreviewResponse(
        token=pending.token,
        action_id=action.spec.id,
        target=details.target,
        risk=action.spec.risk,
        summary=details.summary,
        warnings=list(details.warnings),
        expires_at=pending.expires_at_iso,
    )


async def _handle_execute_request(
    plugin: BasePlugin,
    registry: RunbookRegistry,
    runtime: _RunbookRuntime,
    action_id: str,
    body: RunbookExecuteRequest,
    principal: ManagementPrincipal,
) -> RunbookExecuteResponse:
    action = _require_action(registry, action_id)
    _enforce_action_role(principal, action)
    consumed = _consume_execution_token(runtime, body.token, action.spec.id, principal.identity)
    run_state = _RunState(
        run_id=secrets.token_hex(12),
        action_id=action.spec.id,
        actor=principal.identity,
        target=consumed.target,
        risk=consumed.risk,
        started_at=_utc_now_iso(),
        max_logs=registry.max_logs_per_run,
    )
    runtime.add_run(run_state)
    await _execute_run_state(plugin, registry, action, consumed, principal, run_state)
    return RunbookExecuteResponse(
        run_id=run_state.run_id,
        audit_id=run_state.audit_id,
        action_id=run_state.action_id,
        status=run_state.status,
        summary=run_state.summary,
        logs=list(run_state.logs),
        result=run_state.result,
    )


def _require_run(runtime: _RunbookRuntime, run_id: str) -> _RunState:
    run_state = runtime.get_run(run_id)
    if run_state is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Runbook run not found: {run_id}",
        )
    return run_state


def create_runbook_router(
    plugin: BasePlugin,
    registry: RunbookRegistry,
    *,
    sse_ping_interval: float = 15.0,
) -> APIRouter:
    """Create an APIRouter backed by isolated per-router runbook runtime state."""

    if sse_ping_interval <= 0:
        raise ValueError("sse_ping_interval must be positive")

    runtime = _RunbookRuntime(registry)
    router = APIRouter(tags=[plugin.manifest.id])

    def _require_running() -> None:
        if plugin.state is not PluginState.RUNNING:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Plugin is not running",
            )

    running_dep = [Depends(_require_running)]

    @router.get("/spec", response_model=RunbookSpecResponse, dependencies=running_dep)
    async def get_runbook_spec() -> RunbookSpecResponse:
        return RunbookSpecResponse(
            plugin_id=plugin.manifest.id,
            title=registry.title or plugin.manifest.name,
            title_zh=registry.title_zh,
            description=registry.description or plugin.manifest.description,
            description_zh=registry.description_zh,
            actions=registry.list_specs(),
            recent_runs=await _list_hydrated_recent_runs(plugin, registry, runtime),
        )

    @router.post(
        "/actions/{action_id}/preview",
        response_model=RunbookPreviewResponse,
        dependencies=running_dep,
    )
    async def preview_action(
        action_id: str,
        body: RunbookPreviewRequest,
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> RunbookPreviewResponse:
        return await _handle_preview_request(plugin, registry, runtime, action_id, body, principal)

    @router.post(
        "/actions/{action_id}/execute",
        response_model=RunbookExecuteResponse,
        dependencies=running_dep,
    )
    async def execute_action(
        action_id: str,
        body: RunbookExecuteRequest,
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> RunbookExecuteResponse:
        return await _handle_execute_request(plugin, registry, runtime, action_id, body, principal)

    @router.get("/runs/{run_id}", response_model=RunbookRunDetailResponse, dependencies=running_dep)
    async def get_run_detail(run_id: str) -> RunbookRunDetailResponse:
        return await _resolve_run_detail(plugin, registry, runtime, run_id)

    @router.get("/runs/{run_id}/stream", dependencies=running_dep)
    async def stream_run_logs(request: Request, run_id: str) -> StreamingResponse:
        run_state = _require_run(runtime, run_id)
        return StreamingResponse(
            _stream_run_logs(
                request,
                run_state,
                max_logs_per_run=registry.max_logs_per_run,
                ping_interval=sse_ping_interval,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return router
