"""Comprehensive tests for the schema-driven Python runbook engine and bundled runbook plugin."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from typing import Literal

import httpx2
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr

from reliaforge.app import create_app
from reliaforge.auth import build_management_auth
from reliaforge.config import AppSettings
from reliaforge.events import EventBus
from reliaforge.plugins.context import PluginContext
from reliaforge.plugins.contract import BasePlugin, HealthStatus, PluginHealth, PluginManifest
from reliaforge.runbooks import (
    RunbookAuditReader,
    RunbookContext,
    RunbookPreviewDetails,
    RunbookRegistry,
    _resolve_audit_reader,
    create_runbook_router,
)
from reliaforge.services import ServiceContainer

_PROXY_SECRET_FIXTURE = "test-proxy-value-with-at-least-32-chars"


def _make_manifest(
    plugin_id: str = "ops_tool",
    *,
    dependencies: tuple[dict[str, str], ...] = (),
) -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "id": plugin_id,
            "name": "Ops Tool",
            "version": "1.0.0",
            "description": "Test schema runbook plugin",
            "api_version": "v1",
            "entrypoint": "plugin:Plugin",
            "dependencies": list(dependencies),
            "capabilities": [],
            "frontend": {
                "category": "Operations",
                "ui_mode": "schema",
                "nav": [{"label": "Ops Tool", "path": "", "icon": "terminal", "order": 10}],
                "provides_themes": [],
            },
        }
    )


class _DummyPlugin(BasePlugin):
    def __init__(self, manifest: PluginManifest) -> None:
        super().__init__(manifest)

    async def _on_initialize(self) -> None:
        return None

    async def _on_start(self) -> None:
        return None

    async def _on_stop(self) -> None:
        return None

    def _on_health_check(self) -> PluginHealth:
        return PluginHealth(status=HealthStatus.HEALTHY)


async def _start_dummy_plugin(
    plugin_id: str = "ops_tool",
    *,
    services: ServiceContainer | None = None,
    dependencies: tuple[str, ...] = (),
) -> _DummyPlugin:
    manifest = _make_manifest(
        plugin_id,
        dependencies=tuple({"id": dep, "version": "^1.0.0"} for dep in dependencies),
    )
    plugin = _DummyPlugin(manifest)
    plugin.mark_validated()
    context = PluginContext(
        plugin_id,
        services or ServiceContainer(),
        EventBus(1.0),
        (),
        None,
        dependencies=dependencies,
    )
    assert await plugin.initialize(context)
    assert await plugin.start()
    return plugin


def _build_test_app(
    plugin: BasePlugin,
    registry: RunbookRegistry,
    settings: AppSettings,
    *,
    sse_ping_interval: float = 15.0,
) -> FastAPI:
    app = FastAPI()
    management_auth = build_management_auth(settings)
    router = create_runbook_router(plugin, registry, sse_ping_interval=sse_ping_interval)
    app.include_router(
        router,
        prefix=f"/api/v1/plugins/{plugin.manifest.id}",
        dependencies=[Depends(management_auth)],
    )
    return app


def _dev_settings() -> AppSettings:
    return AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
    )


def _proxy_rbac_settings() -> AppSettings:
    return AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(_PROXY_SECRET_FIXTURE),
        proxy_trusted_networks=["127.0.0.0/8"],
        rbac_operator_groups=("ops-operators",),
        rbac_admin_groups=("ops-admins",),
    )


def _proxy_headers(
    settings: AppSettings,
    identity: str,
    groups: str,
) -> dict[str, str]:
    return {
        settings.proxy_identity_header: identity,
        settings.proxy_secret_header: _PROXY_SECRET_FIXTURE,
        settings.proxy_groups_header: groups,
    }


def _parse_sse_frames(raw_text: str) -> list[tuple[str | None, str]]:
    frames: list[tuple[str | None, str]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        if block.startswith(":"):
            frames.append(("comment", block))
            continue
        event_name: str | None = None
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        frames.append((event_name, "\n".join(data_lines)))
    return frames


class _ModuleLevelParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=64)
    count: int = Field(default=1, ge=1, le=20)


class _SecretParamModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_name: str = Field(min_length=1, max_length=40)
    api_key: SecretStr = SecretStr("placeholder-default-secret")


class _TypedReturnModel(BaseModel):
    model_config = ConfigDict(frozen=True)

    target: str
    ok: bool


def test_registry_validation_and_parameter_schema_inference() -> None:
    with pytest.raises(ValueError, match="token_ttl_seconds"):
        RunbookRegistry(token_ttl_seconds=0)
    with pytest.raises(ValueError, match="max_pending_tokens"):
        RunbookRegistry(max_pending_tokens=0)
    with pytest.raises(ValueError, match="max_runs"):
        RunbookRegistry(max_runs=0)
    with pytest.raises(ValueError, match="max_logs_per_run"):
        RunbookRegistry(max_logs_per_run=0)
    with pytest.raises(ValueError, match="action_timeout_seconds"):
        RunbookRegistry(action_timeout_seconds=-1)

    registry = RunbookRegistry(title="Ops", title_zh="运维")

    with pytest.raises(ValueError, match="invalid runbook action id"):
        registry.action("BadAction", "Bad")

    with pytest.raises(TypeError, match="async function"):

        @registry.action("sync.bad", "Sync")  # type: ignore[arg-type]
        def sync_handler(ctx: RunbookContext) -> None:
            return None

    with pytest.raises(TypeError, match="params_model"):

        @registry.action("bad.model", "Bad", params_model=str)  # type: ignore[arg-type]
        async def bad_model_handler(ctx: RunbookContext) -> None:
            return None

    with pytest.raises(TypeError, match="RunbookContext"):

        @registry.action("missing.ctx", "Missing")
        async def missing_ctx_handler(params: _ModuleLevelParams) -> None:
            return None

    with pytest.raises(TypeError, match=r"\(ctx\) or \(params, ctx\)"):

        @registry.action("zero.args", "Zero")
        async def zero_arg_handler() -> None:
            return None

    with pytest.raises(TypeError, match="annotate a Pydantic BaseModel"):

        @registry.action("untyped.two", "Untyped")
        async def untyped_two(a: object, b: object) -> None:
            return None

    @registry.action("ctx.only", "Context Only", confirm=False)
    async def ctx_only(ctx: RunbookContext) -> dict[str, str]:
        return {"actor": ctx.actor}

    @registry.action("params.first", "Params First")
    async def params_first(params: _ModuleLevelParams, ctx: RunbookContext) -> _TypedReturnModel:
        return _TypedReturnModel(target=params.target, ok=True)

    @registry.action("ctx.first", "Context First")
    async def ctx_first(ctx: RunbookContext, params: _SecretParamModel) -> dict[str, str]:
        return {"service_name": params.service_name}

    with pytest.raises(ValueError, match="duplicate runbook action id"):
        registry.action("ctx.only", "Dup")

    specs = {spec.id: spec for spec in registry.list_specs()}
    assert specs["ctx.only"].parameters_schema == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    assert "target" in specs["params.first"].parameters_schema["properties"]  # type: ignore[operator]
    secret_props = specs["ctx.first"].parameters_schema["properties"]
    assert isinstance(secret_props, dict)
    api_key_schema = secret_props["api_key"]
    assert isinstance(api_key_schema, dict)
    assert api_key_schema["format"] == "password"
    assert api_key_schema["writeOnly"] is True
    assert "default" not in api_key_schema
    assert "placeholder-default-secret" not in json.dumps(specs["ctx.first"].parameters_schema)


async def test_spec_preview_execute_replay_expiry_mismatch_and_validation() -> None:
    now_box = [100.0]

    def fake_clock() -> float:
        return now_box[0]

    registry = RunbookRegistry(
        title="Core Ops",
        title_zh="核心运维",
        description="Core runbook operations",
        description_zh="核心运维操作",
        token_ttl_seconds=10.0,
        max_pending_tokens=2,
        max_runs=2,
        max_logs_per_run=2,
        clock=fake_clock,
    )

    @registry.action(
        "health.check",
        "Health Check",
        risk="safe",
        minimum_role="viewer",
        confirm=False,
    )
    async def health_check(ctx: RunbookContext) -> dict[str, str]:
        ctx.log("step one")
        ctx.log("step two")
        ctx.log("step three")
        return {"status": "ok"}

    @registry.action(
        "region.bounce",
        "Bounce Region",
        risk="destructive",
        minimum_role="operator",
        confirm=True,
        preview_builder=lambda plugin, params: RunbookPreviewDetails(
            target=params.target,
            summary=f"Bounce {params.target} on {plugin.manifest.id}",
            warnings=["Service will briefly restart."],
        ),
    )
    async def bounce_region(ctx: RunbookContext, params: _ModuleLevelParams) -> _TypedReturnModel:
        ctx.log(f"bouncing {params.target} x{params.count}", level="WARNING")
        return _TypedReturnModel(target=params.target, ok=True)

    plugin = await _start_dummy_plugin()
    app = _build_test_app(plugin, registry, _dev_settings())

    with pytest.raises(ValueError, match="sse_ping_interval"):
        create_runbook_router(plugin, registry, sse_ping_interval=0)

    transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        spec = await client.get("/api/v1/plugins/ops_tool/spec")
        assert spec.status_code == 200
        spec_json = spec.json()
        assert spec_json["plugin_id"] == "ops_tool"
        assert spec_json["title"] == "Core Ops"
        assert spec_json["title_zh"] == "核心运维"
        assert spec_json["recent_runs"] == []

        # Unknown action -> 404
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/missing.op/preview",
                json={"params": {}},
            )
        ).status_code == 404
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/missing.op/execute",
                json={"token": "example-unknown-token"},
            )
        ).status_code == 404

        # Invalid params -> 422
        bad_params = await client.post(
            "/api/v1/plugins/ops_tool/actions/region.bounce/preview",
            json={"params": {"target": "", "count": 99}},
        )
        assert bad_params.status_code == 422

        # confirm=False still validates via preview -> execute
        health_preview = await client.post(
            "/api/v1/plugins/ops_tool/actions/health.check/preview",
            json={"params": {}},
        )
        assert health_preview.status_code == 200
        health_token = health_preview.json()["token"]
        assert health_preview.json()["target"] == "ops_tool:health.check"

        # Mismatched action -> 400
        wrong_action = await client.post(
            "/api/v1/plugins/ops_tool/actions/region.bounce/execute",
            json={"token": health_token},
        )
        assert wrong_action.status_code == 400

        # Valid execution with bounded max_logs_per_run=2
        health_exec = await client.post(
            "/api/v1/plugins/ops_tool/actions/health.check/execute",
            json={"token": health_token},
        )
        assert health_exec.status_code == 200
        health_data = health_exec.json()
        assert health_data["status"] == "succeeded"
        assert len(health_data["logs"]) == 2
        assert [entry["message"] for entry in health_data["logs"]] == ["step two", "step three"]

        # Replay same token -> 400
        replay = await client.post(
            "/api/v1/plugins/ops_tool/actions/health.check/execute",
            json={"token": health_token},
        )
        assert replay.status_code == 400

        # Unknown token -> 400
        unknown_tok = await client.post(
            "/api/v1/plugins/ops_tool/actions/health.check/execute",
            json={"token": "placeholder-never-issued"},
        )
        assert unknown_tok.status_code == 400

        # Token expiry -> 400
        expiring_preview = await client.post(
            "/api/v1/plugins/ops_tool/actions/region.bounce/preview",
            json={"params": {"target": "edge-node-1", "count": 2}},
        )
        assert expiring_preview.status_code == 200
        assert expiring_preview.json()["warnings"] == ["Service will briefly restart."]
        expiring_token = expiring_preview.json()["token"]
        now_box[0] += 11.0
        expired_exec = await client.post(
            "/api/v1/plugins/ops_tool/actions/region.bounce/execute",
            json={"token": expiring_token},
        )
        assert expired_exec.status_code == 400

        # max_pending_tokens=2 evicts oldest when 3rd is issued
        p1 = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/region.bounce/preview",
                json={"params": {"target": "n1"}},
            )
        ).json()["token"]
        p2 = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/region.bounce/preview",
                json={"params": {"target": "n2"}},
            )
        ).json()["token"]
        p3 = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/region.bounce/preview",
                json={"params": {"target": "n3"}},
            )
        ).json()["token"]
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/region.bounce/execute",
                json={"token": p1},
            )
        ).status_code == 400
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/region.bounce/execute",
                json={"token": p2},
            )
        ).status_code == 200
        r3 = await client.post(
            "/api/v1/plugins/ops_tool/actions/region.bounce/execute",
            json={"token": p3},
        )
        assert r3.status_code == 200
        assert r3.json()["result"] == {"target": "n3", "ok": True}

        # max_runs=2 evicted the earliest run (health_data["run_id"])
        assert (
            await client.get(f"/api/v1/plugins/ops_tool/runs/{health_data['run_id']}")
        ).status_code == 404
        detail = await client.get(f"/api/v1/plugins/ops_tool/runs/{r3.json()['run_id']}")
        assert detail.status_code == 200
        assert detail.json()["target"] == "n3"
        assert detail.json()["actor"] == "local-development"

        recent = (await client.get("/api/v1/plugins/ops_tool/spec")).json()["recent_runs"]
        assert len(recent) == 2
        assert recent[0]["run_id"] == r3.json()["run_id"]


async def test_rbac_actor_binding_stopped_plugin_and_failure_isolation() -> None:
    settings = _proxy_rbac_settings()
    registry = RunbookRegistry(action_timeout_seconds=0.05)

    class _FailParams(BaseModel):
        model_config = ConfigDict(extra="forbid")
        mode: Literal["error", "timeout", "ok"] = "ok"

    @registry.action(
        "viewer.read",
        "Viewer Read",
        risk="safe",
        minimum_role="viewer",
        confirm=False,
    )
    async def viewer_read(ctx: RunbookContext) -> dict[str, str]:
        ctx.log("read executed")
        return {"role": ctx.role}

    @registry.action(
        "operator.write",
        "Operator Write",
        risk="reversible",
        minimum_role="operator",
        confirm=True,
    )
    async def operator_write(params: _FailParams, ctx: RunbookContext) -> dict[str, str]:
        ctx.log(f"running mode {params.mode}")
        if params.mode == "error":
            raise RuntimeError("sensitive-internal-stack-message")
        if params.mode == "timeout":
            await asyncio.sleep(0.3)
        return {"mode": params.mode}

    @registry.action(
        "admin.destroy",
        "Admin Destroy",
        risk="destructive",
        minimum_role="admin",
        confirm=True,
    )
    async def admin_destroy(ctx: RunbookContext) -> dict[str, bool]:
        return {"destroyed": True}

    plugin = await _start_dummy_plugin()
    app = _build_test_app(plugin, registry, settings)

    viewer_headers = _proxy_headers(settings, "viewer-1", "read-only")
    operator_headers = _proxy_headers(settings, "operator-1", "ops-operators")
    other_operator_headers = _proxy_headers(settings, "operator-2", "ops-operators")
    admin_headers = _proxy_headers(settings, "admin-1", "ops-admins")

    transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        # Viewer blocked on operator & admin previews
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/operator.write/preview",
                json={"params": {}},
                headers=viewer_headers,
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/admin.destroy/preview",
                json={"params": {}},
                headers=viewer_headers,
            )
        ).status_code == 403

        # Operator allowed on operator action, blocked on admin action
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/admin.destroy/preview",
                json={"params": {}},
                headers=operator_headers,
            )
        ).status_code == 403
        op_preview = await client.post(
            "/api/v1/plugins/ops_tool/actions/operator.write/preview",
            json={"params": {"mode": "ok"}},
            headers=operator_headers,
        )
        assert op_preview.status_code == 200
        op_token = op_preview.json()["token"]

        # Viewer cannot execute even with leaked token (role check 403)
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/operator.write/execute",
                json={"token": op_token},
                headers=viewer_headers,
            )
        ).status_code == 403

        # Another operator cannot consume operator-1's token (actor mismatch 403)
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/operator.write/execute",
                json={"token": op_token},
                headers=other_operator_headers,
            )
        ).status_code == 403

        # Original operator succeeds
        ok_exec = await client.post(
            "/api/v1/plugins/ops_tool/actions/operator.write/execute",
            json={"token": op_token},
            headers=operator_headers,
        )
        assert ok_exec.status_code == 200
        assert ok_exec.json()["status"] == "succeeded"

        # Admin can run destructive action
        adm_preview = await client.post(
            "/api/v1/plugins/ops_tool/actions/admin.destroy/preview",
            json={"params": {}},
            headers=admin_headers,
        )
        assert adm_preview.status_code == 200
        assert adm_preview.json()["warnings"] == [
            "This action is destructive and cannot be automatically undone."
        ]
        adm_exec = await client.post(
            "/api/v1/plugins/ops_tool/actions/admin.destroy/execute",
            json={"token": adm_preview.json()["token"]},
            headers=admin_headers,
        )
        assert adm_exec.status_code == 200
        assert adm_exec.json()["result"] == {"destroyed": True}

        # Unhandled exception maps safely without leaking raw message
        err_tok = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/operator.write/preview",
                json={"params": {"mode": "error"}},
                headers=operator_headers,
            )
        ).json()["token"]
        err_exec = await client.post(
            "/api/v1/plugins/ops_tool/actions/operator.write/execute",
            json={"token": err_tok},
            headers=operator_headers,
        )
        assert err_exec.status_code == 200
        assert err_exec.json()["status"] == "failed"
        assert err_exec.json()["summary"] == "Action failed (RuntimeError)"
        assert "sensitive-internal-stack-message" not in err_exec.text

        # Timeout maps safely to failed with TimeoutError type name
        to_tok = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/operator.write/preview",
                json={"params": {"mode": "timeout"}},
                headers=operator_headers,
            )
        ).json()["token"]
        to_exec = await client.post(
            "/api/v1/plugins/ops_tool/actions/operator.write/execute",
            json={"token": to_tok},
            headers=operator_headers,
        )
        assert to_exec.status_code == 200
        assert to_exec.json()["status"] == "failed"
        assert to_exec.json()["summary"] == "Action failed (TimeoutError)"

        # Stopped plugin -> 503 on all routes
        await plugin.stop()
        assert (
            await client.get("/api/v1/plugins/ops_tool/spec", headers=viewer_headers)
        ).status_code == 503
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/viewer.read/preview",
                json={"params": {}},
                headers=viewer_headers,
            )
        ).status_code == 503
        assert (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/viewer.read/execute",
                json={"token": "placeholder-tok"},
                headers=viewer_headers,
            )
        ).status_code == 503
        assert (
            await client.get(
                f"/api/v1/plugins/ops_tool/runs/{ok_exec.json()['run_id']}",
                headers=viewer_headers,
            )
        ).status_code == 503
        assert (
            await client.get(
                f"/api/v1/plugins/ops_tool/runs/{ok_exec.json()['run_id']}/stream",
                headers=viewer_headers,
            )
        ).status_code == 503


async def test_sse_replay_and_live_streaming_with_keepalive() -> None:
    registry = RunbookRegistry(action_timeout_seconds=5.0)
    started_event = asyncio.Event()
    release_event = asyncio.Event()

    @registry.action(
        "live.stream",
        "Live Stream",
        risk="safe",
        minimum_role="viewer",
        confirm=False,
    )
    async def live_stream(ctx: RunbookContext) -> dict[str, str]:
        ctx.log("before-gate")
        started_event.set()
        await release_event.wait()
        ctx.log("after-gate")
        return {"summary": "Stream finished"}

    plugin = await _start_dummy_plugin()
    app = _build_test_app(plugin, registry, _dev_settings(), sse_ping_interval=0.05)

    transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        assert (await client.get("/api/v1/plugins/ops_tool/runs/missing/stream")).status_code == 404

        tok = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/live.stream/preview",
                json={"params": {}},
            )
        ).json()["token"]

        exec_task = asyncio.create_task(
            client.post(
                "/api/v1/plugins/ops_tool/actions/live.stream/execute",
                json={"token": tok},
            )
        )
        await asyncio.wait_for(started_event.wait(), timeout=2.0)

        spec = (await client.get("/api/v1/plugins/ops_tool/spec")).json()
        running_runs = spec["recent_runs"]
        assert len(running_runs) == 1
        assert running_runs[0]["status"] == "running"
        run_id = running_runs[0]["run_id"]

        collected_chunks: list[str] = []

        async def _consume_sse() -> httpx2.Response:
            async with client.stream(
                "GET",
                f"/api/v1/plugins/ops_tool/runs/{run_id}/stream",
            ) as stream_resp:
                assert stream_resp.status_code == 200
                assert stream_resp.headers["cache-control"] == "no-cache"
                assert stream_resp.headers["x-accel-buffering"] == "no"
                async for text_chunk in stream_resp.aiter_text():
                    collected_chunks.append(text_chunk)
                return stream_resp

        sse_task = asyncio.create_task(_consume_sse())
        # Allow keepalive ping to emit while run is paused on release_event
        await asyncio.sleep(0.15)
        release_event.set()

        exec_resp, _ = await asyncio.gather(exec_task, sse_task)
        assert exec_resp.status_code == 200
        live_frames = _parse_sse_frames("".join(collected_chunks))
        assert any(kind == "comment" for kind, _ in live_frames)
        log_messages = [
            json.loads(payload)["message"] for kind, payload in live_frames if kind == "log"
        ]
        assert log_messages == ["before-gate", "after-gate"]
        assert live_frames[-1][0] == "done"
        assert json.loads(live_frames[-1][1])["status"] == "succeeded"

        # Replay after completion immediately yields logs + done without blocking
        replay_resp = await client.get(f"/api/v1/plugins/ops_tool/runs/{run_id}/stream")
        assert replay_resp.status_code == 200
        replay_frames = _parse_sse_frames(replay_resp.text)
        assert [
            json.loads(payload)["message"] for kind, payload in replay_frames if kind == "log"
        ] == ["before-gate", "after-gate"]
        assert replay_frames[-1][0] == "done"


async def test_optional_audit_integration_supports_both_services_and_isolates_errors() -> None:
    class _AuditView:
        def __init__(self, audit_id: str) -> None:
            self.id = audit_id

    class _GoodAuditService:
        def __init__(self, return_id: str) -> None:
            self.calls: list[dict[str, JsonValue]] = []
            self._return_id = return_id

        async def record(self, entry: dict[str, JsonValue]) -> _AuditView:
            self.calls.append(entry)
            return _AuditView(self._return_id)

    class _FailingAuditService:
        async def record(self, entry: dict[str, JsonValue]) -> object:
            raise RuntimeError("audit database locked")

    class _IncompatibleAuditService:
        pass

    async def _run_with_service(
        service_name: str,
        service_obj: object,
        *,
        declare_dep: bool = True,
    ) -> tuple[dict[str, object], object]:
        services = ServiceContainer()
        services.register(service_name, "ops_audit", service_obj)
        deps = ("ops_audit",) if declare_dep else ()
        plugin = await _start_dummy_plugin(services=services, dependencies=deps)
        registry = RunbookRegistry()

        @registry.action("audit.op", "Audited Op", risk="sensitive", minimum_role="operator")
        async def audit_op(ctx: RunbookContext) -> dict[str, bool]:
            ctx.log("done")
            return {"ok": True}

        app = _build_test_app(plugin, registry, _dev_settings())
        transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            tok = (
                await client.post(
                    "/api/v1/plugins/ops_tool/actions/audit.op/preview",
                    json={"params": {}},
                )
            ).json()["token"]
            resp = await client.post(
                "/api/v1/plugins/ops_tool/actions/audit.op/execute",
                json={"token": tok},
            )
            assert resp.status_code == 200
            return resp.json(), service_obj

    recorder_svc = _GoodAuditService("audit-rec-1")
    res1, _ = await _run_with_service("ops_audit.recorder", recorder_svc)
    assert res1["audit_id"] == "audit-rec-1"
    assert len(recorder_svc.calls) == 1
    assert set(recorder_svc.calls[0]) == {
        "plugin_id",
        "actor",
        "action",
        "target",
        "risk",
        "outcome",
        "reason",
        "metadata",
    }
    metadata = recorder_svc.calls[0]["metadata"]
    assert isinstance(metadata, dict)
    assert "token" not in metadata

    legacy_svc = _GoodAuditService("audit-leg-2")
    res2, _ = await _run_with_service("ops.audit", legacy_svc)
    assert res2["audit_id"] == "audit-leg-2"

    undeclared_res, _ = await _run_with_service(
        "ops_audit.recorder", _GoodAuditService("never"), declare_dep=False
    )
    assert undeclared_res["audit_id"] is None

    incompatible_res, _ = await _run_with_service("ops_audit.recorder", _IncompatibleAuditService())
    assert incompatible_res["audit_id"] is None

    failing_res, _ = await _run_with_service("ops_audit.recorder", _FailingAuditService())
    assert failing_res["audit_id"] is None
    assert failing_res["status"] == "succeeded"


def test_multiple_app_instances_do_not_share_runbook_state(test_settings: AppSettings) -> None:
    app_one = create_app(test_settings)
    app_two = create_app(test_settings)

    with TestClient(app_one) as client_one, TestClient(app_two) as client_two:
        preview = client_one.post(
            "/api/v1/plugins/runbook/actions/service.health_check/preview",
            json={"params": {}},
        )
        assert preview.status_code == 200
        token_one = preview.json()["token"]

        # Token issued by app_one is unknown in app_two
        assert (
            client_two.post(
                "/api/v1/plugins/runbook/actions/service.health_check/execute",
                json={"token": token_one},
            ).status_code
            == 400
        )

        # Execute on app_one succeeds and does not leak into app_two recent_runs
        exec_one = client_one.post(
            "/api/v1/plugins/runbook/actions/service.health_check/execute",
            json={"token": token_one},
        )
        assert exec_one.status_code == 200
        assert len(client_one.get("/api/v1/plugins/runbook/spec").json()["recent_runs"]) == 1
        assert client_two.get("/api/v1/plugins/runbook/spec").json()["recent_runs"] == []


def test_bundled_runbook_plugin_actions_rbac_and_preserved_preview(
    test_settings: AppSettings,
) -> None:
    with TestClient(create_app(test_settings)) as client:
        catalog_item = client.get("/api/v1/plugins/runbook").json()
        assert catalog_item["dependencies"] == [
            {"id": "demo", "version": "^1.0.0", "optional": False}
        ]
        assert catalog_item["capabilities"] == ["runbook.preview"]
        assert catalog_item["frontend"] == {
            "category": "Examples",
            "ui_mode": "schema",
            "nav": [
                {
                    "label": "Runbooks",
                    "label_zh": "运维手册",
                    "path": "",
                    "icon": "terminal",
                    "order": 30,
                    "section": "operations",
                }
            ],
            "provides_themes": [],
            "entry_url": None,
            "style_url": None,
        }

        # Existing GET /preview remains unchanged
        legacy_preview = client.get("/api/v1/plugins/runbook/preview")
        assert legacy_preview.status_code == 200
        assert legacy_preview.json()["greeting"] == "Hello from ReliaForge, operator!"

        spec = client.get("/api/v1/plugins/runbook/spec")
        assert spec.status_code == 200
        actions = {item["id"]: item for item in spec.json()["actions"]}
        assert list(actions) == [
            "service.health_check",
            "cache.purge_namespace",
            "traffic.drain_region",
        ]
        assert actions["service.health_check"]["minimum_role"] == "viewer"
        assert actions["service.health_check"]["confirm"] is False
        assert actions["cache.purge_namespace"]["minimum_role"] == "operator"
        assert actions["cache.purge_namespace"]["confirm"] is True
        assert actions["traffic.drain_region"]["minimum_role"] == "admin"
        assert actions["traffic.drain_region"]["risk"] == "destructive"

    proxy_settings = _proxy_rbac_settings()
    viewer_headers = _proxy_headers(proxy_settings, "viewer-user", "readers")
    operator_headers = _proxy_headers(proxy_settings, "operator-user", "ops-operators")
    admin_headers = _proxy_headers(proxy_settings, "admin-user", "ops-admins")

    with TestClient(create_app(proxy_settings), client=("127.0.0.1", 50000)) as client:
        # Viewer can execute service.health_check, blocked on purge & drain
        health_tok = client.post(
            "/api/v1/plugins/runbook/actions/service.health_check/preview",
            json={"params": {}},
            headers=viewer_headers,
        ).json()["token"]
        health_res = client.post(
            "/api/v1/plugins/runbook/actions/service.health_check/execute",
            json={"token": health_tok},
            headers=viewer_headers,
        )
        assert health_res.status_code == 200
        assert health_res.json()["result"]["greeting"] == "Hello from ReliaForge, operator!"

        assert (
            client.post(
                "/api/v1/plugins/runbook/actions/cache.purge_namespace/preview",
                json={"params": {"namespace": "edge-api"}},
                headers=viewer_headers,
            ).status_code
            == 403
        )

        # Operator can purge cache (dry_run and live), blocked on drain_region
        purge_preview = client.post(
            "/api/v1/plugins/runbook/actions/cache.purge_namespace/preview",
            json={"params": {"namespace": "edge-api", "dry_run": True, "max_keys": 50}},
            headers=operator_headers,
        )
        assert purge_preview.status_code == 200
        assert purge_preview.json()["target"] == "edge-api"
        purge_exec = client.post(
            "/api/v1/plugins/runbook/actions/cache.purge_namespace/execute",
            json={"token": purge_preview.json()["token"]},
            headers=operator_headers,
        )
        assert purge_exec.status_code == 200
        assert purge_exec.json()["result"]["evicted_keys"] == 0
        assert purge_exec.json()["result"]["matched_keys"] == 50

        assert (
            client.post(
                "/api/v1/plugins/runbook/actions/traffic.drain_region/preview",
                json={"params": {"region": "us-east", "reason": "Scheduled maintenance"}},
                headers=operator_headers,
            ).status_code
            == 403
        )

        # Admin blank reason -> 422; valid reason -> succeeds
        assert (
            client.post(
                "/api/v1/plugins/runbook/actions/traffic.drain_region/preview",
                json={"params": {"region": "us-east", "reason": "   "}},
                headers=admin_headers,
            ).status_code
            == 422
        )
        drain_preview = client.post(
            "/api/v1/plugins/runbook/actions/traffic.drain_region/preview",
            json={
                "params": {
                    "region": "eu-central",
                    "grace_seconds": 45,
                    "reason": "Regional canary rollback",
                }
            },
            headers=admin_headers,
        )
        assert drain_preview.status_code == 200
        assert drain_preview.json()["target"] == "eu-central"
        drain_exec = client.post(
            "/api/v1/plugins/runbook/actions/traffic.drain_region/execute",
            json={"token": drain_preview.json()["token"]},
            headers=admin_headers,
        )
        assert drain_exec.status_code == 200
        assert drain_exec.json()["result"]["active_weight"] == 0
        assert drain_exec.json()["result"]["drained"] is True


async def test_preview_builder_async_and_failure_isolation() -> None:
    registry = RunbookRegistry()

    async def async_preview(params: _ModuleLevelParams) -> RunbookPreviewDetails:
        await asyncio.sleep(0)
        return RunbookPreviewDetails(target=params.target, summary=f"Async {params.target}")

    def failing_preview() -> RunbookPreviewDetails:
        raise RuntimeError("sensitive-preview-failure")

    @registry.action(
        "async.preview",
        "Async Preview",
        preview_builder=async_preview,
    )
    async def async_action(params: _ModuleLevelParams, ctx: RunbookContext) -> dict[str, str]:
        return {"target": params.target}

    @registry.action(
        "broken.preview",
        "Broken Preview",
        preview_builder=failing_preview,
    )
    async def broken_action(ctx: RunbookContext) -> dict[str, bool]:
        return {"ok": True}

    plugin = await _start_dummy_plugin()
    app = _build_test_app(plugin, registry, _dev_settings())
    transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        ok = await client.post(
            "/api/v1/plugins/ops_tool/actions/async.preview/preview",
            json={"params": {"target": "cache-01"}},
        )
        assert ok.status_code == 200
        assert ok.json()["summary"] == "Async cache-01"

        err = await client.post(
            "/api/v1/plugins/ops_tool/actions/broken.preview/preview",
            json={"params": {}},
        )
        assert err.status_code == 500
        assert err.json() == {"detail": "Internal server error"}
        assert "sensitive-preview-failure" not in err.text


def test_runbook_context_standalone_logging() -> None:
    manifest = _make_manifest()
    plugin = _DummyPlugin(manifest)
    ctx = RunbookContext(plugin, "tester", "operator", "run-1", "act.1", max_logs=2)
    ctx.log("first")
    ctx.log("second", level="WARNING")
    ctx.log("third", level="ERROR")
    assert len(ctx._logs) == 2
    assert [entry.message for entry in ctx._logs] == ["second", "third"]


async def test_sse_disconnect_cleans_up_subscriber_queue() -> None:
    from reliaforge.runbooks import RunbookLogEntry, _RunState, _stream_run_logs

    run_state = _RunState(
        run_id="run-disconnect",
        action_id="live.stream",
        actor="tester",
        target="ops_tool",
        risk="safe",
        started_at="2026-11-29T00:00:00Z",
        max_logs=10,
    )

    class _FakeRequest:
        def __init__(self) -> None:
            self.checks = 0

        async def is_disconnected(self) -> bool:
            self.checks += 1
            if self.checks == 1:
                run_state.append_log(
                    RunbookLogEntry(
                        timestamp="2026-11-29T00:00:01Z",
                        level="INFO",
                        message="live-line",
                    )
                )
                return False
            return True

    stream = _stream_run_logs(
        _FakeRequest(),  # type: ignore[arg-type]
        run_state,
        max_logs_per_run=10,
        ping_interval=15.0,
    )
    chunks = [chunk async for chunk in stream]
    assert len(chunks) == 1
    assert '"message":"live-line"' in chunks[0]
    assert len(run_state.subscribers) == 0


class _DeployEnv(StrEnum):
    STAGING = "staging"
    PRODUCTION = "production"


class _EndpointSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(
        title="Host",
        description="Endpoint hostname",
        json_schema_extra={
            "title_zh": "节点主机",
            "description_zh": "目标节点主机名",
            "placeholder_zh": "node-01.example.com",
        },
    )


class _BilingualRunbookParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_host: str = Field(
        title="Service Host",
        description="Target host name",
        json_schema_extra={
            "title_zh": "服务主机",
            "description_zh": "目标主机名称",
            "placeholder_zh": "api.example.com",
        },
    )
    namespace: str | None = Field(
        default=None,
        json_schema_extra={
            "title_zh": "命名空间",
            "description_zh": "可选命名空间",
            "placeholder_zh": "default",
        },
    )
    mode: Literal["fast", "safe"] = Field(
        default="fast",
        json_schema_extra={
            "title_zh": "执行模式",
            "description_zh": "运行模式选择",
        },
    )
    env: _DeployEnv = Field(
        default=_DeployEnv.STAGING,
        json_schema_extra={
            "title_zh": "部署环境",
            "description_zh": "目标部署环境",
        },
    )
    tags: list[str] = Field(
        default_factory=list,
        json_schema_extra={
            "title_zh": "标签列表",
            "description_zh": "过滤标签集合",
        },
    )
    endpoints: list[_EndpointSpec] = Field(
        default_factory=list,
        json_schema_extra={
            "title_zh": "节点列表",
            "description_zh": "需要操作的节点清单",
        },
    )
    primary_endpoint: _EndpointSpec = Field(
        json_schema_extra={
            "title_zh": "主节点",
            "description_zh": "首选节点配置",
        },
    )
    api_token: SecretStr = Field(
        default=SecretStr("placeholder-api-token"),
        json_schema_extra={
            "title_zh": "访问令牌",
            "description_zh": "用于鉴权的密钥",
            "placeholder_zh": "输入访问令牌",
        },
    )
    secondary_token: SecretStr | None = Field(
        default=SecretStr("placeholder-optional-secret"),
        json_schema_extra={
            "title_zh": "备用令牌",
            "description_zh": "可选备用密钥",
        },
    )
    custom_password: str = Field(
        default="placeholder-custom-pass",
        json_schema_extra={
            "format": "password",
            "writeOnly": True,
            "title_zh": "自定义密码",
            "description_zh": "扩展密码字段",
        },
    )


async def test_bilingual_parameter_schema_metadata_and_secret_stripping() -> None:
    registry = RunbookRegistry(title="Bilingual Ops", title_zh="双语运维")

    @registry.action("bilingual.deploy", "Deploy Service", title_zh="部署服务")
    async def deploy_service(
        params: _BilingualRunbookParams,
        ctx: RunbookContext,
    ) -> dict[str, str]:
        return {"host": params.service_host, "actor": ctx.actor}

    plugin = await _start_dummy_plugin()
    app = _build_test_app(plugin, registry, _dev_settings())
    transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        spec_resp = await client.get("/api/v1/plugins/ops_tool/spec")
        assert spec_resp.status_code == 200
        schema = spec_resp.json()["actions"][0]["parameters_schema"]

    props = schema["properties"]
    defs = schema["$defs"]
    assert "service_host" in schema["required"]
    assert props["service_host"]["title_zh"] == "服务主机"
    assert props["service_host"]["description_zh"] == "目标主机名称"
    assert props["service_host"]["placeholder_zh"] == "api.example.com"

    assert "anyOf" in props["namespace"]
    assert props["namespace"]["title_zh"] == "命名空间"
    assert props["namespace"]["description_zh"] == "可选命名空间"
    assert props["namespace"]["placeholder_zh"] == "default"

    assert props["mode"]["enum"] == ["fast", "safe"]
    assert props["mode"]["title_zh"] == "执行模式"
    assert props["mode"]["description_zh"] == "运行模式选择"

    assert props["env"]["$ref"] == "#/$defs/_DeployEnv"
    assert props["env"]["title_zh"] == "部署环境"
    assert props["env"]["description_zh"] == "目标部署环境"
    assert defs["_DeployEnv"]["enum"] == ["staging", "production"]

    assert props["tags"]["type"] == "array"
    assert props["tags"]["title_zh"] == "标签列表"
    assert props["tags"]["description_zh"] == "过滤标签集合"

    assert props["endpoints"]["items"]["$ref"] == "#/$defs/_EndpointSpec"
    assert props["endpoints"]["title_zh"] == "节点列表"
    assert props["primary_endpoint"]["$ref"] == "#/$defs/_EndpointSpec"
    assert props["primary_endpoint"]["title_zh"] == "主节点"
    assert props["primary_endpoint"]["description_zh"] == "首选节点配置"

    endpoint_host = defs["_EndpointSpec"]["properties"]["host"]
    assert endpoint_host["title_zh"] == "节点主机"
    assert endpoint_host["description_zh"] == "目标节点主机名"
    assert endpoint_host["placeholder_zh"] == "node-01.example.com"

    for secret_key, expected_title_zh in (
        ("api_token", "访问令牌"),
        ("secondary_token", "备用令牌"),
        ("custom_password", "自定义密码"),
    ):
        assert "default" not in props[secret_key]
        assert props[secret_key]["title_zh"] == expected_title_zh
    assert props["api_token"]["placeholder_zh"] == "输入访问令牌"
    assert props["secondary_token"]["description_zh"] == "可选备用密钥"
    assert props["custom_password"]["description_zh"] == "扩展密码字段"

    rendered = json.dumps(schema, ensure_ascii=False)
    for leaked in (
        "placeholder-api-token",
        "placeholder-optional-secret",
        "placeholder-custom-pass",
    ):
        assert leaked not in rendered


class _FakeAuditRecord:
    def __init__(
        self,
        *,
        entry_id: str,
        timestamp: datetime | str,
        action: str,
        actor: str = "ops-user",
        target: str = "edge-api",
        risk: str = "sensitive",
        outcome: str = "succeeded",
        reason: str | None = None,
        metadata: dict[str, JsonValue] | None = None,
    ) -> None:
        self.id = entry_id
        self.timestamp = timestamp
        self.action = action
        self.actor = actor
        self.target = target
        self.risk = risk
        self.outcome = outcome
        self.reason = reason
        self.metadata = metadata if metadata is not None else {}


class _FakeAuditService:
    def __init__(self, entries: Sequence[object]) -> None:
        self.entries = list(entries)
        self.query_calls: list[dict[str, object]] = []
        self.recorded_entries: list[dict[str, JsonValue]] = []

    async def record(self, entry: dict[str, JsonValue]) -> _FakeAuditRecord:
        self.recorded_entries.append(entry)
        return _FakeAuditRecord(
            entry_id=f"aud-live-{len(self.recorded_entries)}",
            timestamp=datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC),
            action=str(entry["action"]),
            actor=str(entry["actor"]),
            target=str(entry["target"]),
            risk=str(entry["risk"]),
            outcome=str(entry["outcome"]),
            reason=str(entry["reason"]),
            metadata=entry["metadata"] if isinstance(entry["metadata"], dict) else {},
        )

    async def query(
        self,
        *,
        plugin_id: str | None = None,
        actor: str | None = None,
        outcome: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[object]:
        self.query_calls.append(
            {
                "plugin_id": plugin_id,
                "actor": actor,
                "outcome": outcome,
                "limit": limit,
                "offset": offset,
            }
        )
        return self.entries


async def test_resolve_audit_reader_handles_missing_undeclared_incompatible_and_legacy() -> None:
    uninitialized = _DummyPlugin(_make_manifest())
    assert _resolve_audit_reader(uninitialized) is None

    class _WriteOnlyAudit:
        async def record(self, entry: dict[str, JsonValue]) -> dict[str, str]:
            return {"id": "aud-1"}

    services_write_only = ServiceContainer()
    services_write_only.register("ops_audit.recorder", "ops_audit", _WriteOnlyAudit())
    plugin_write_only = await _start_dummy_plugin(
        services=services_write_only,
        dependencies=("ops_audit",),
    )
    assert _resolve_audit_reader(plugin_write_only) is None

    services_undeclared = ServiceContainer()
    services_undeclared.register("ops_audit.recorder", "ops_audit", _FakeAuditService([]))
    plugin_undeclared = await _start_dummy_plugin(services=services_undeclared, dependencies=())
    assert _resolve_audit_reader(plugin_undeclared) is None

    legacy_reader = _FakeAuditService([])
    services_legacy = ServiceContainer()
    services_legacy.register("ops.audit", "ops_audit", legacy_reader)
    plugin_legacy = await _start_dummy_plugin(
        services=services_legacy,
        dependencies=("ops_audit",),
    )
    resolved = _resolve_audit_reader(plugin_legacy)
    assert resolved is legacy_reader
    assert isinstance(resolved, RunbookAuditReader)


async def test_audit_hydration_merges_dedupes_sorts_and_reconstructs_runs() -> None:
    plus_two = timezone(timedelta(hours=2))
    seeded_entries: list[object] = [
        _FakeAuditRecord(
            entry_id="aud-skip",
            timestamp=datetime(2026, 11, 29, 10, 5, 0, tzinfo=UTC),
            action="   ",
        ),
        {
            "id": "aud-dict-oldest",
            "timestamp": "2026-11-29T09:00:00Z",
            "action": "cache.purge",
            "target": "sessions",
            "risk": "unsupported-risk",
            "outcome": "denied",
            "reason": "",
            "metadata": {},
        },
        _FakeAuditRecord(
            entry_id="aud-attr-mid",
            timestamp=datetime(2026, 11, 29, 11, 30, 0, 500000, tzinfo=plus_two),
            action="region.drain",
            actor="sre-alice",
            target="eu-central",
            risk="sensitive",
            outcome="succeeded",
            reason="Drained region cleanly",
            metadata={"run_id": "run-persisted-mid"},
        ),
        _FakeAuditRecord(
            entry_id="aud-attr-whole",
            timestamp=datetime(2026, 11, 29, 9, 30, 0),
            action="node.cordon",
            actor="sre-bob",
            target="node-02",
            risk="reversible",
            outcome="failed",
            reason="",
            metadata={"run_id": "run-persisted-whole"},
        ),
    ]
    audit_service = _FakeAuditService(seeded_entries)
    services = ServiceContainer()
    services.register("ops_audit.recorder", "ops_audit", audit_service)
    plugin = await _start_dummy_plugin(services=services, dependencies=("ops_audit",))

    registry = RunbookRegistry(max_runs=3)

    @registry.action("live.check", "Live Check", confirm=False)
    async def live_check(ctx: RunbookContext) -> dict[str, str]:
        ctx.log("checking live state")
        return {"summary": "Live summary from memory"}

    app = _build_test_app(plugin, registry, _dev_settings())
    transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        tok = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/live.check/preview",
                json={"params": {}},
            )
        ).json()["token"]
        live_exec = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/live.check/execute",
                json={"token": tok},
            )
        ).json()
        live_run_id = live_exec["run_id"]

        # Inject duplicate audit record for the live run with stale summary/actor
        audit_service.entries.append(
            _FakeAuditRecord(
                entry_id="aud-live-dup",
                timestamp=datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC),
                action="live.check",
                actor="stale-audit-actor",
                target="ops_tool:live.check",
                risk="reversible",
                outcome="succeeded",
                reason="Stale audit summary",
                metadata={"run_id": live_run_id},
            )
        )

        spec_resp = await client.get("/api/v1/plugins/ops_tool/spec")
        assert spec_resp.status_code == 200
        assert audit_service.query_calls[-1] == {
            "plugin_id": "ops_tool",
            "actor": None,
            "outcome": None,
            "limit": 3,
            "offset": 0,
        }
        recent_runs = spec_resp.json()["recent_runs"]
        assert len(recent_runs) == 3
        assert [item["run_id"] for item in recent_runs] == [
            live_run_id,
            "run-persisted-mid",
            "run-persisted-whole",
        ]
        assert recent_runs[0]["summary"] == "Live summary from memory"
        assert recent_runs[0]["actor"] == "local-development"
        assert recent_runs[1]["started_at"] == "2026-11-29T09:30:00.500000Z"
        assert recent_runs[1]["finished_at"] == "2026-11-29T09:30:00.500000Z"
        assert recent_runs[1]["status"] == "succeeded"
        assert recent_runs[2]["started_at"] == "2026-11-29T09:30:00Z"
        assert recent_runs[2]["status"] == "failed"
        assert recent_runs[2]["summary"] == "node.cordon (node-02)"

        # Persisted run lookup via metadata["run_id"]
        detail_mid = await client.get("/api/v1/plugins/ops_tool/runs/run-persisted-mid")
        assert detail_mid.status_code == 200
        assert detail_mid.json() == {
            "run_id": "run-persisted-mid",
            "audit_id": "aud-attr-mid",
            "action_id": "region.drain",
            "actor": "sre-alice",
            "target": "eu-central",
            "risk": "sensitive",
            "status": "succeeded",
            "started_at": "2026-11-29T09:30:00.500000Z",
            "finished_at": "2026-11-29T09:30:00.500000Z",
            "summary": "Drained region cleanly",
            "logs": [],
            "result": None,
        }

        # Persisted run lookup via entry.id fallback with actor/risk defaults
        detail_dict = await client.get("/api/v1/plugins/ops_tool/runs/aud-dict-oldest")
        assert detail_dict.status_code == 200
        assert detail_dict.json() == {
            "run_id": "aud-dict-oldest",
            "audit_id": "aud-dict-oldest",
            "action_id": "cache.purge",
            "actor": "unknown",
            "target": "sessions",
            "risk": "reversible",
            "status": "failed",
            "started_at": "2026-11-29T09:00:00Z",
            "finished_at": "2026-11-29T09:00:00Z",
            "summary": "cache.purge (sessions)",
            "logs": [],
            "result": None,
        }

        assert (
            await client.get("/api/v1/plugins/ops_tool/runs/nonexistent-run")
        ).status_code == 404


async def test_audit_hydration_isolates_errors_and_propagates_cancellation() -> None:
    class _BrokenAuditReader:
        def __init__(self, exc_factory: type[BaseException]) -> None:
            self._exc_factory = exc_factory

        async def query(
            self,
            *,
            plugin_id: str | None = None,
            actor: str | None = None,
            outcome: str | None = None,
            limit: int = 50,
            offset: int = 0,
        ) -> Sequence[object]:
            raise self._exc_factory("audit backend unavailable")

    services = ServiceContainer()
    services.register("ops_audit.recorder", "ops_audit", _BrokenAuditReader(RuntimeError))
    plugin = await _start_dummy_plugin(services=services, dependencies=("ops_audit",))
    registry = RunbookRegistry()

    @registry.action("safe.op", "Safe Op", confirm=False)
    async def safe_op(ctx: RunbookContext) -> dict[str, bool]:
        return {"ok": True}

    app = _build_test_app(plugin, registry, _dev_settings())
    transport = httpx2.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        tok = (
            await client.post(
                "/api/v1/plugins/ops_tool/actions/safe.op/preview",
                json={"params": {}},
            )
        ).json()["token"]
        exec_resp = await client.post(
            "/api/v1/plugins/ops_tool/actions/safe.op/execute",
            json={"token": tok},
        )
        assert exec_resp.status_code == 200

        spec_resp = await client.get("/api/v1/plugins/ops_tool/spec")
        assert spec_resp.status_code == 200
        assert len(spec_resp.json()["recent_runs"]) == 1
        assert spec_resp.json()["recent_runs"][0]["run_id"] == exec_resp.json()["run_id"]
        assert (await client.get("/api/v1/plugins/ops_tool/runs/missing-id")).status_code == 404

    cancel_services = ServiceContainer()
    cancel_services.register(
        "ops_audit.recorder",
        "ops_audit",
        _BrokenAuditReader(asyncio.CancelledError),
    )
    cancel_plugin = await _start_dummy_plugin(services=cancel_services, dependencies=("ops_audit",))
    cancel_app = _build_test_app(cancel_plugin, registry, _dev_settings())
    cancel_transport = httpx2.ASGITransport(app=cancel_app, client=("127.0.0.1", 50000))
    async with httpx2.AsyncClient(
        transport=cancel_transport,
        base_url="http://127.0.0.1:8000",
    ) as cancel_client:
        with pytest.raises(asyncio.CancelledError):
            await cancel_client.get("/api/v1/plugins/ops_tool/spec")
        with pytest.raises(asyncio.CancelledError):
            await cancel_client.get("/api/v1/plugins/ops_tool/runs/some-run")
