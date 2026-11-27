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
)
from reliaforge.config import AppSettings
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
