"""Configuration and management-auth fail-closed behavior."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

import pytest
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from starlette.requests import HTTPConnection

from reliaforge.app import create_app
from reliaforge.auth import (
    ManagementPrincipal,
    build_management_auth,
    current_principal,
    has_minimum_role,
    parse_groups_header,
    require_minimum_role,
    resolve_role,
    try_authenticate_connection,
)
from reliaforge.config import AppSettings, parse_group_values
from reliaforge.events import PluginEvent


def test_production_development_auth_is_rejected() -> None:
    with pytest.raises(ValidationError, match="production requires proxy"):
        AppSettings(
            environment="production",
            host="127.0.0.1",
            auth_mode="development",
        )


def test_development_auth_non_loopback_host_is_rejected() -> None:
    with pytest.raises(ValidationError, match="loopback"):
        AppSettings(
            environment="development",
            host="0.0.0.0",
            auth_mode="development",
        )


def test_wildcard_cors_and_trusted_origins_are_rejected() -> None:
    with pytest.raises(ValidationError, match="wildcard CORS"):
        AppSettings(
            environment="test",
            host="127.0.0.1",
            auth_mode="development",
            cors_origins=["*"],
        )

    with pytest.raises(ValidationError, match="explicit HTTP origins"):
        AppSettings(
            environment="test",
            host="127.0.0.1",
            auth_mode="development",
            cors_origins=["http://127.0.0.1:5530/"],
        )

    with pytest.raises(ValidationError, match="wildcard trusted"):
        AppSettings(
            environment="test",
            host="127.0.0.1",
            auth_mode="development",
            trusted_origins=["*"],
        )

    with pytest.raises(ValidationError, match="explicit HTTP origins"):
        AppSettings(
            environment="test",
            host="127.0.0.1",
            auth_mode="development",
            trusted_origins=["https://console.example.com/sub"],
        )


def test_cors_is_absent_by_default_and_supports_write_methods_when_configured() -> None:
    origin = "http://127.0.0.1:5530"
    default_settings = AppSettings(
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
    )
    with TestClient(create_app(default_settings)) as client:
        response = client.get("/api/v1/status", headers={"Origin": origin})
        assert "access-control-allow-origin" not in response.headers

    configured_settings = AppSettings(
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
        cors_origins=[origin],
    )
    with TestClient(create_app(configured_settings)) as client:
        response = client.get("/api/v1/status", headers={"Origin": origin})
        assert response.headers["access-control-allow-origin"] == origin
        assert "access-control-allow-credentials" not in response.headers

        for method in ("PUT", "PATCH", "DELETE"):
            method_preflight = client.options(
                "/api/v1/plugins/demo/item",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": method,
                    "Access-Control-Request-Headers": "Accept, Content-Type",
                },
            )
            assert method_preflight.status_code == 200

        preflight = client.options(
            "/api/v1/plugins/demo/restart",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": configured_settings.proxy_secret_header,
            },
        )
        assert preflight.status_code == 400


def test_proxy_auth_rejects_weak_secret_and_missing_trusted_network() -> None:
    with pytest.raises(ValidationError, match="strong injected shared secret"):
        AppSettings(
            environment="production",
            host="0.0.0.0",
            auth_mode="proxy",
            proxy_shared_secret=SecretStr("replace-with-a-random-value"),
            proxy_trusted_networks=["127.0.0.0/8"],
        )
    with pytest.raises(ValidationError, match="trusted network"):
        AppSettings(
            environment="production",
            host="0.0.0.0",
            auth_mode="proxy",
            proxy_shared_secret=SecretStr("a" * 32),
        )
    with pytest.raises(ValidationError, match="printable ASCII"):
        AppSettings(
            environment="production",
            host="0.0.0.0",
            auth_mode="proxy",
            proxy_shared_secret=SecretStr("密" * 32),
            proxy_trusted_networks=["127.0.0.0/8"],
        )
    with pytest.raises(ValidationError, match="must not trust every address"):
        AppSettings(
            environment="production",
            host="0.0.0.0",
            auth_mode="proxy",
            proxy_shared_secret=SecretStr("a" * 32),
            proxy_trusted_networks=["0.0.0.0/0"],
        )
    with pytest.raises(ValidationError, match="identity and secret headers must differ"):
        AppSettings(
            environment="production",
            host="0.0.0.0",
            auth_mode="proxy",
            proxy_identity_header="X-ReliaForge-Header",
            proxy_secret_header="x-reliaforge-header",
            proxy_shared_secret=SecretStr("a" * 32),
            proxy_trusted_networks=["127.0.0.0/8"],
        )


def test_development_management_rejects_cross_origin_writes() -> None:
    allowed_origin = "http://127.0.0.1:5530"
    trusted_origin = "https://console.example.com"
    settings = AppSettings(
        environment="test",
        host="127.0.0.1",
        port=8000,
        auth_mode="development",
        plugin_entry_points=False,
        cors_origins=[allowed_origin],
        trusted_origins=[trusted_origin],
    )
    with TestClient(create_app(settings), client=("127.0.0.1", 50000)) as client:
        rejected = client.post(
            "/api/v1/plugins/runbook/restart",
            headers={"Origin": "https://untrusted.example"},
        )
        assert rejected.status_code == 403
        assert rejected.json() == {"detail": "Development management origin is not allowed"}

        cross_site = client.post(
            "/api/v1/plugins/runbook/restart",
            headers={"Origin": allowed_origin, "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_site.status_code == 403

        dns_rebinding = client.post(
            "/api/v1/plugins/runbook/restart",
            headers={"Origin": "https://evil.example", "Host": "evil.example"},
        )
        assert dns_rebinding.status_code == 403

        malformed = client.post(
            "/api/v1/plugins/runbook/restart",
            headers={"Origin": "http://[::1"},
        )
        assert malformed.status_code == 403

        assert (
            client.post(
                "/api/v1/plugins/runbook/restart",
                headers={"Origin": allowed_origin},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/plugins/runbook/restart",
                headers={"Origin": trusted_origin},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/plugins/runbook/restart",
                headers={"Origin": "http://127.0.0.1:8000"},
            ).status_code
            == 200
        )
        assert client.post("/api/v1/plugins/runbook/restart").status_code == 200


def test_proxy_auth_requires_headers_enforces_csrf_and_records_actor() -> None:
    shared_value = "test-proxy-value-with-at-least-32-chars"
    trusted_origin = "https://console.example.com"
    settings = AppSettings(
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
        trusted_origins=[trusted_origin],
    )
    app = create_app(settings)
    recorded_events: list[PluginEvent] = []

    async def capture_lifecycle(event: PluginEvent) -> None:
        recorded_events.append(event)

    app.state.plugin_manager._events.subscribe(
        "platform.plugin.lifecycle",
        "test_actor",
        capture_lifecycle,
    )
    valid_headers = {
        settings.proxy_identity_header: "ops-admin",
        settings.proxy_secret_header: shared_value,
    }
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/v1/plugins").status_code == 200
        assert client.get("/api/v1/plugins/demo/greeting").status_code == 401
        assert client.post("/api/v1/plugins/demo/restart").status_code == 401
        assert (
            client.post(
                "/api/v1/plugins/demo/restart",
                headers={
                    settings.proxy_identity_header: "ops-admin",
                    settings.proxy_secret_header: "wrong-value",
                },
            ).status_code
            == 403
        )
        # Proxy mode rejects CSRF Sec-Fetch-Site and untrusted Origin even with valid credentials.
        assert (
            client.post(
                "/api/v1/plugins/runbook/restart",
                headers={**valid_headers, "Sec-Fetch-Site": "cross-site"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/plugins/runbook/restart",
                headers={**valid_headers, "Origin": "https://evil.example"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/plugins/runbook/restart",
                headers={**valid_headers, "Origin": "null"},
            ).status_code
            == 403
        )
        # Same-host Origin matches Host header cleanly even across TLS-terminated proxy.
        same_host = client.post(
            "/api/v1/plugins/runbook/restart",
            headers={
                **valid_headers,
                "Origin": "https://reliaforge.example.com",
                "Host": "reliaforge.example.com",
            },
        )
        assert same_host.status_code == 200

        accepted = client.get("/api/v1/plugins/demo/greeting", headers=valid_headers)
        assert accepted.status_code == 200

        restarted = client.post(
            "/api/v1/plugins/runbook/restart",
            headers={**valid_headers, "Origin": trusted_origin},
        )
        assert restarted.status_code == 200
        assert restarted.json()["state"] == "running"

    assert len(recorded_events) == 2
    assert recorded_events[0].payload["actor"] == "ops-admin"
    assert recorded_events[1].payload["actor"] == "ops-admin"


def test_proxy_auth_rejects_valid_headers_from_untrusted_peer() -> None:
    shared_value = "test-proxy-value-with-at-least-32-chars"
    settings = AppSettings(
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
    )
    with TestClient(create_app(settings), client=("203.0.113.10", 50000)) as client:
        response = client.post(
            "/api/v1/plugins/demo/restart",
            headers={
                settings.proxy_identity_header: "test-user",
                settings.proxy_secret_header: shared_value,
                "X-Forwarded-For": "127.0.0.1",
                "X-Real-IP": "127.0.0.1",
            },
        )
        assert response.status_code == 403
        assert response.json() == {"detail": "Management proxy is not trusted"}


def test_production_disables_api_documentation_endpoints() -> None:
    settings = AppSettings(
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr("test-proxy-value-with-at-least-32-chars"),
        proxy_trusted_networks=["127.0.0.0/8"],
    )
    with TestClient(create_app(settings), client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/v1/docs").status_code == 404
        assert client.get("/api/v1/openapi.json").status_code == 404


@contextmanager
def _ws_and_write_test_app(
    settings: AppSettings,
    *,
    client_addr: tuple[str, int] = ("127.0.0.1", 50000),
) -> Iterator[TestClient]:
    app = create_app(settings)
    management_auth = build_management_auth(settings)
    router = APIRouter(dependencies=[Depends(management_auth)])

    @router.put("/item")
    async def put_item(
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> dict[str, str]:
        return {"actor": principal.identity, "method": "PUT"}

    @router.patch("/item")
    async def patch_item(
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> dict[str, str]:
        return {"actor": principal.identity, "method": "PATCH"}

    @router.delete("/item")
    async def delete_item(
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> dict[str, str]:
        return {"actor": principal.identity, "method": "DELETE"}

    @router.websocket("/ws")
    async def ws_endpoint(
        websocket: WebSocket,
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> None:
        await websocket.accept()
        await websocket.send_json({"actor": principal.identity, "source": principal.source})
        await websocket.close()

    unprotected = APIRouter()

    @unprotected.get("/unprotected-principal")
    async def missing_principal(
        conn: HTTPConnection,
    ) -> dict[str, str]:
        return {"actor": current_principal(conn).identity}

    @unprotected.websocket("/unprotected-ws-principal")
    async def missing_ws_principal(websocket: WebSocket) -> None:
        await websocket.accept()
        _ = current_principal(websocket)

    app.include_router(router, prefix="/api/v1/test-auth")
    app.include_router(unprotected, prefix="/api/v1/test-auth")
    with TestClient(app, client=client_addr) as client:
        yield client


def test_unified_http_methods_and_websocket_auth_in_development_and_proxy_modes() -> None:
    dev_settings = AppSettings(
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
        trusted_origins=["https://console.example.com"],
    )
    with _ws_and_write_test_app(dev_settings) as client:
        for method in ("put", "patch", "delete"):
            assert getattr(client, method)("/api/v1/test-auth/item").json() == {
                "actor": "local-development",
                "method": method.upper(),
            }
            assert (
                getattr(client, method)(
                    "/api/v1/test-auth/item",
                    headers={"Origin": "https://evil.example"},
                ).status_code
                == 403
            )
            assert (
                getattr(client, method)(
                    "/api/v1/test-auth/item",
                    headers={"Sec-Fetch-Site": "cross-site"},
                ).status_code
                == 403
            )

        assert client.get("/api/v1/test-auth/unprotected-principal").status_code == 401
        with pytest.raises(WebSocketDisconnect) as ws_unauth:
            with client.websocket_connect("/api/v1/test-auth/unprotected-ws-principal") as ws:
                ws.receive_text()
        assert ws_unauth.value.code == 1008

        with client.websocket_connect(
            "/api/v1/test-auth/ws",
            headers={"Origin": "https://console.example.com"},
        ) as ws:
            assert ws.receive_json() == {"actor": "local-development", "source": "development"}

        with pytest.raises(WebSocketDisconnect) as ws_bad_origin:
            with client.websocket_connect(
                "/api/v1/test-auth/ws",
                headers={"Origin": "https://evil.example"},
            ):
                pass
        assert ws_bad_origin.value.code == 1008

        with pytest.raises(WebSocketDisconnect) as ws_cross_site:
            with client.websocket_connect(
                "/api/v1/test-auth/ws",
                headers={"Sec-Fetch-Site": "cross-site"},
            ):
                pass
        assert ws_cross_site.value.code == 1008

        with pytest.raises(WebSocketDisconnect) as ws_malformed_origin:
            with client.websocket_connect(
                "/api/v1/test-auth/ws",
                headers={"Origin": "http://[::1"},
            ):
                pass
        assert ws_malformed_origin.value.code == 1008

    with _ws_and_write_test_app(
        dev_settings, client_addr=("198.51.100.10", 50000)
    ) as remote_client:
        with pytest.raises(WebSocketDisconnect) as ws_non_loopback:
            with remote_client.websocket_connect("/api/v1/test-auth/ws"):
                pass
        assert ws_non_loopback.value.code == 1008

    shared_value = "test-proxy-value-with-at-least-32-chars"
    proxy_settings = AppSettings(
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
        trusted_origins=["https://console.example.com"],
    )
    proxy_headers = {
        proxy_settings.proxy_identity_header: "sre-lead",
        proxy_settings.proxy_secret_header: shared_value,
    }
    with _ws_and_write_test_app(proxy_settings) as client:
        with pytest.raises(WebSocketDisconnect) as ws_missing_auth:
            with client.websocket_connect("/api/v1/test-auth/ws"):
                pass
        assert ws_missing_auth.value.code == 1008

        with pytest.raises(WebSocketDisconnect) as ws_bad_origin:
            with client.websocket_connect(
                "/api/v1/test-auth/ws",
                headers={**proxy_headers, "Origin": "https://evil.example"},
            ):
                pass
        assert ws_bad_origin.value.code == 1008

        with client.websocket_connect(
            "/api/v1/test-auth/ws",
            headers={**proxy_headers, "Origin": "https://console.example.com"},
        ) as ws:
            assert ws.receive_json() == {"actor": "sre-lead", "source": "proxy"}


def test_rbac_group_config_parsing_and_proxy_header_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert parse_group_values(None) == ()
    assert parse_group_values("") == ()
    assert parse_group_values("   ,  ") == ()
    assert parse_group_values("ops, sre , ops, ") == ("ops", "sre")
    assert parse_group_values('["platform-admin", "sre", "platform-admin", "  "]') == (
        "platform-admin",
        "sre",
    )
    assert parse_group_values(["ops", " sre ", ""]) == ("ops", "sre")
    assert parse_group_values(("a", "b", "a")) == ("a", "b")
    assert parse_group_values({"solo"}) == ("solo",)
    assert parse_group_values(frozenset({"only"})) == ("only",)

    for bad_value in ("[broken", '["ok", 123]', "[123]", 42):
        with pytest.raises(ValueError):
            parse_group_values(bad_value)

    monkeypatch.setenv("RELIAFORGE_RBAC_OPERATOR_GROUPS", "ops, sre, ops")
    monkeypatch.setenv("RELIAFORGE_RBAC_ADMIN_GROUPS", '["admins", "ops-lead", "admins"]')
    env_settings = AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
    )
    assert env_settings.rbac_operator_groups == ("ops", "sre")
    assert env_settings.rbac_admin_groups == ("admins", "ops-lead")

    monkeypatch.setenv("RELIAFORGE_RBAC_ADMIN_GROUPS", "[broken-json")
    with pytest.raises(ValidationError, match="valid JSON"):
        AppSettings(
            _env_file=None,
            environment="test",
            host="127.0.0.1",
            auth_mode="development",
            plugin_entry_points=False,
        )
    monkeypatch.delenv("RELIAFORGE_RBAC_OPERATOR_GROUPS")
    monkeypatch.delenv("RELIAFORGE_RBAC_ADMIN_GROUPS")

    shared_value = "test-proxy-value-with-at-least-32-chars"
    with pytest.raises(ValidationError, match="non-empty"):
        AppSettings(
            _env_file=None,
            environment="production",
            host="0.0.0.0",
            auth_mode="proxy",
            proxy_groups_header="   ",
            proxy_shared_secret=SecretStr(shared_value),
            proxy_trusted_networks=["127.0.0.0/8"],
        )
    for conflicting_header in ("x-reliaforge-identity", "X-RELIAFORGE-PROXY-SECRET"):
        with pytest.raises(ValidationError, match="groups header must differ"):
            AppSettings(
                _env_file=None,
                environment="production",
                host="0.0.0.0",
                auth_mode="proxy",
                proxy_groups_header=conflicting_header,
                proxy_shared_secret=SecretStr(shared_value),
                proxy_trusted_networks=["127.0.0.0/8"],
            )


def test_parse_groups_header_and_role_resolution() -> None:
    assert parse_groups_header(None) == ()
    assert parse_groups_header("") == ()
    assert parse_groups_header("   ") == ()
    assert parse_groups_header("ops, sre , ops, ") == ("ops", "sre")
    assert parse_groups_header('["ops", "sre", "ops", "", 123, null]') == ("ops", "sre")
    assert parse_groups_header("[broken-json") == ()
    assert parse_groups_header("[ops, sre]") == ()
    assert parse_groups_header('{"ops": true}') == ('{"ops": true}',)

    assert has_minimum_role("viewer", "viewer") is True
    assert has_minimum_role("viewer", "operator") is False
    assert has_minimum_role("operator", "viewer") is True
    assert has_minimum_role("operator", "operator") is True
    assert has_minimum_role("operator", "admin") is False
    assert has_minimum_role("admin", "viewer") is True
    assert has_minimum_role("admin", "operator") is True
    assert has_minimum_role("admin", "admin") is True

    dev_settings = AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
        rbac_admin_groups=["admins"],
    )
    assert resolve_role((), dev_settings) == "admin"

    shared_value = "test-proxy-value-with-at-least-32-chars"
    compat_proxy = AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
    )
    assert resolve_role((), compat_proxy) == "admin"
    assert resolve_role(("any-group",), compat_proxy) == "admin"

    rbac_proxy = AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
        rbac_operator_groups=["sre-ops"],
        rbac_admin_groups=["platform-admins"],
    )
    assert resolve_role((), rbac_proxy) == "viewer"
    assert resolve_role(("observers",), rbac_proxy) == "viewer"
    assert resolve_role(("sre-ops",), rbac_proxy) == "operator"
    assert resolve_role(("sre-ops", "platform-admins"), rbac_proxy) == "admin"

    operator_only_proxy = AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
        rbac_operator_groups=["sre-ops"],
    )
    assert resolve_role(("observers",), operator_only_proxy) == "viewer"
    assert resolve_role(("sre-ops",), operator_only_proxy) == "operator"

    admin_only_proxy = AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
        rbac_admin_groups=["platform-admins"],
    )
    assert resolve_role(("sre-ops",), admin_only_proxy) == "viewer"
    assert resolve_role(("platform-admins",), admin_only_proxy) == "admin"

    unauth_conn = HTTPConnection(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/plugins",
            "headers": [],
            "client": ("127.0.0.1", 50000),
        }
    )
    assert try_authenticate_connection(unauth_conn, rbac_proxy) is None
    auth_conn = HTTPConnection(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/plugins",
            "headers": [
                (b"x-reliaforge-identity", b"ops-user"),
                (b"x-reliaforge-proxy-secret", shared_value.encode("ascii")),
                (b"x-reliaforge-groups", b"sre-ops"),
            ],
            "client": ("127.0.0.1", 50000),
        }
    )
    resolved_principal = try_authenticate_connection(auth_conn, rbac_proxy)
    assert resolved_principal is not None
    assert resolved_principal.identity == "ops-user"
    assert resolved_principal.role == "operator"
    assert resolved_principal.groups == ("sre-ops",)


def test_rbac_api_me_catalog_filtering_lifecycle_and_websocket_gates() -> None:
    shared_value = "test-proxy-value-with-at-least-32-chars"
    settings = AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
        rbac_operator_groups=["sre-ops"],
        rbac_admin_groups=["platform-admins"],
    )
    app = create_app(settings)
    management_auth = build_management_auth(settings)
    rbac_router = APIRouter(dependencies=[Depends(management_auth)])

    @rbac_router.get(
        "/operator-only",
        dependencies=[Depends(require_minimum_role("operator"))],
    )
    async def operator_only(
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> dict[str, str]:
        return {"identity": principal.identity, "role": principal.role}

    @rbac_router.websocket(
        "/ws-operator",
        dependencies=[Depends(require_minimum_role("operator"))],
    )
    async def ws_operator(
        websocket: WebSocket,
        principal: Annotated[ManagementPrincipal, Depends(current_principal)],
    ) -> None:
        await websocket.accept()
        await websocket.send_json({"identity": principal.identity, "role": principal.role})
        await websocket.close()

    app.include_router(rbac_router, prefix="/api/v1/test-rbac")

    unprotected_rbac = APIRouter()

    @unprotected_rbac.get(
        "/missing-auth-http",
        dependencies=[Depends(require_minimum_role("viewer"))],
    )
    async def missing_auth_http() -> dict[str, str]:
        return {"ok": "never"}

    @unprotected_rbac.websocket(
        "/missing-auth-ws",
        dependencies=[Depends(require_minimum_role("viewer"))],
    )
    async def missing_auth_ws(websocket: WebSocket) -> None:
        await websocket.accept()

    app.include_router(unprotected_rbac, prefix="/api/v1/test-rbac")

    def make_headers(identity: str, groups_header: str | None = None) -> dict[str, str]:
        headers = {
            settings.proxy_identity_header: identity,
            settings.proxy_secret_header: shared_value,
        }
        if groups_header is not None:
            headers[settings.proxy_groups_header] = groups_header
        return headers

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # Public probes and status remain unauthenticated.
        assert client.get("/api/v1/live").status_code == 200
        assert client.get("/api/v1/ready").status_code == 200
        assert client.get("/api/v1/status").status_code == 200

        # /api/v1/me requires management auth, and require_minimum_role fails closed without auth.
        assert client.get("/api/v1/me").status_code == 401
        assert client.get("/api/v1/test-rbac/missing-auth-http").status_code == 401
        with pytest.raises(WebSocketDisconnect) as ws_unauth_role:
            with client.websocket_connect("/api/v1/test-rbac/missing-auth-ws"):
                pass
        assert ws_unauth_role.value.code == 1008

        # Public catalog succeeds unauthenticated, stripping available_actions.
        anon_catalog = client.get("/api/v1/plugins")
        assert anon_catalog.status_code == 200
        assert all(item["available_actions"] == [] for item in anon_catalog.json()["plugins"])
        anon_runbook = client.get("/api/v1/plugins/runbook")
        assert anon_runbook.status_code == 200
        assert anon_runbook.json()["available_actions"] == []

        # Viewer via unrecognized or malformed groups header.
        viewer_headers = make_headers("alice-viewer", "[broken-json")
        viewer_me = client.get("/api/v1/me", headers=viewer_headers)
        assert viewer_me.status_code == 200
        assert viewer_me.json() == {
            "identity": "alice-viewer",
            "source": "proxy",
            "role": "viewer",
            "groups": [],
        }
        assert (
            client.get("/api/v1/plugins/runbook", headers=viewer_headers).json()[
                "available_actions"
            ]
            == []
        )
        assert (
            client.get("/api/v1/test-rbac/operator-only", headers=viewer_headers).status_code == 403
        )
        with pytest.raises(WebSocketDisconnect) as ws_viewer_denied:
            with client.websocket_connect("/api/v1/test-rbac/ws-operator", headers=viewer_headers):
                pass
        assert ws_viewer_denied.value.code == 1008

        # Operator via JSON array groups header.
        operator_headers = make_headers("bob-operator", '["sre-ops", "read-only"]')
        operator_me = client.get("/api/v1/me", headers=operator_headers)
        assert operator_me.status_code == 200
        assert operator_me.json() == {
            "identity": "bob-operator",
            "source": "proxy",
            "role": "operator",
            "groups": ["sre-ops", "read-only"],
        }
        assert (
            client.get("/api/v1/plugins/runbook", headers=operator_headers).json()[
                "available_actions"
            ]
            == []
        )
        assert client.get("/api/v1/test-rbac/operator-only", headers=operator_headers).json() == {
            "identity": "bob-operator",
            "role": "operator",
        }
        with client.websocket_connect(
            "/api/v1/test-rbac/ws-operator",
            headers=operator_headers,
        ) as ws:
            assert ws.receive_json() == {"identity": "bob-operator", "role": "operator"}

        # Viewer and operator are denied lifecycle mutations (403).
        for action in ("start", "stop", "restart"):
            viewer_post = client.post(
                f"/api/v1/plugins/runbook/{action}",
                headers=viewer_headers,
            )
            assert viewer_post.status_code == 403
            assert viewer_post.json() == {"detail": "Insufficient role: requires admin"}
            operator_post = client.post(
                f"/api/v1/plugins/runbook/{action}",
                headers=operator_headers,
            )
            assert operator_post.status_code == 403
            assert operator_post.json() == {"detail": "Insufficient role: requires admin"}

        # Admin via comma-separated groups header gets full catalog actions and lifecycle control.
        admin_headers = make_headers("carol-admin", "sre-ops, platform-admins")
        admin_me = client.get("/api/v1/me", headers=admin_headers)
        assert admin_me.status_code == 200
        assert admin_me.json() == {
            "identity": "carol-admin",
            "source": "proxy",
            "role": "admin",
            "groups": ["sre-ops", "platform-admins"],
        }
        admin_catalog = {
            item["id"]: item
            for item in client.get("/api/v1/plugins", headers=admin_headers).json()["plugins"]
        }
        assert admin_catalog["runbook"]["available_actions"] == ["stop", "restart"]
        assert client.get("/api/v1/plugins/runbook", headers=admin_headers).json()[
            "available_actions"
        ] == ["stop", "restart"]
        assert client.post("/api/v1/plugins/runbook/stop", headers=admin_headers).status_code == 200
        assert (
            client.post("/api/v1/plugins/runbook/start", headers=admin_headers).status_code == 200
        )
        assert (
            client.post("/api/v1/plugins/runbook/restart", headers=admin_headers).status_code == 200
        )

    dev_settings = AppSettings(
        _env_file=None,
        environment="development",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
        rbac_admin_groups=["platform-admins"],
    )
    with TestClient(create_app(dev_settings), client=("127.0.0.1", 50000)) as dev_client:
        dev_me = dev_client.get("/api/v1/me")
        assert dev_me.status_code == 200
        assert dev_me.json() == {
            "identity": "local-development",
            "source": "development",
            "role": "admin",
            "groups": [],
        }
