"""Management authentication dependencies for HTTP, SSE, and WebSocket routes."""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable, Iterable
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException, WebSocketException, status
from pydantic import BaseModel
from starlette.requests import HTTPConnection

from reliaforge.config import AppSettings

_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

ManagementRole = Literal["viewer", "operator", "admin"]
ROLE_RANK: dict[ManagementRole, int] = {"viewer": 0, "operator": 1, "admin": 2}


class ManagementPrincipal(BaseModel):
    """Minimal authenticated identity passed to management routes."""

    identity: str
    source: str
    groups: tuple[str, ...] = ()
    role: ManagementRole = "admin"


def _dedupe_group_items(items: Iterable[object]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def parse_groups_header(raw_value: str | None) -> tuple[str, ...]:
    """Safely parse comma-separated or JSON-array group header values."""

    if raw_value is None:
        return ()
    stripped = raw_value.strip()
    if not stripped:
        return ()
    if stripped.startswith("["):
        try:
            parsed: object = json.loads(stripped)
        except json.JSONDecodeError:
            return ()
        if not isinstance(parsed, list):
            return ()
        return _dedupe_group_items(parsed)
    return _dedupe_group_items(stripped.split(","))


def resolve_role(groups: tuple[str, ...], settings: AppSettings) -> ManagementRole:
    """Resolve management role from runtime mode and authenticated group membership."""

    if settings.auth_mode == "development":
        return "admin"
    if not settings.rbac_operator_groups and not settings.rbac_admin_groups:
        return "admin"
    group_set = set(groups)
    if any(group in group_set for group in settings.rbac_admin_groups):
        return "admin"
    if any(group in group_set for group in settings.rbac_operator_groups):
        return "operator"
    return "viewer"


def has_minimum_role(role: ManagementRole, minimum_role: ManagementRole) -> bool:
    """Return whether ``role`` meets or exceeds ``minimum_role``."""

    return ROLE_RANK[role] >= ROLE_RANK[minimum_role]


class ManagementAuthError(Exception):
    """Raised when connection authentication or origin validation fails."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


ManagementAuth = Callable[[HTTPConnection], Awaitable[ManagementPrincipal]]


def _requires_origin_check(conn: HTTPConnection) -> bool:
    if conn.scope.get("type") == "websocket":
        return True
    method = str(conn.scope.get("method", "GET")).upper()
    return method not in _SAFE_HTTP_METHODS


def _is_allowed_origin(origin: str, conn: HTTPConnection, settings: AppSettings) -> bool:
    try:
        parsed = urlsplit(origin.strip())
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return False
    normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    allowed_origins = {
        *(value.rstrip("/").lower() for value in settings.cors_origins),
        *(value.rstrip("/").lower() for value in settings.trusted_origins),
    }
    if settings.auth_mode == "development":
        host = f"[{settings.host}]" if ":" in settings.host else settings.host
        allowed_origins.add(f"http://{host.lower()}:{settings.port}")
        return normalized in allowed_origins
    if normalized in allowed_origins:
        return True
    host_header = conn.headers.get("host", "").strip().lower()
    return bool(host_header) and parsed.netloc.lower() == host_header


def _validate_origin_and_csrf(conn: HTTPConnection, settings: AppSettings) -> None:
    if not _requires_origin_check(conn):
        return
    denied_detail = (
        "Development management origin is not allowed"
        if settings.auth_mode == "development"
        else "Management origin is not allowed"
    )
    if conn.headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        raise ManagementAuthError(status.HTTP_403_FORBIDDEN, denied_detail)
    origin = conn.headers.get("origin")
    if origin is not None and not _is_allowed_origin(origin, conn, settings):
        raise ManagementAuthError(status.HTTP_403_FORBIDDEN, denied_detail)


def _authenticate_development(
    conn: HTTPConnection,
    settings: AppSettings,
) -> ManagementPrincipal:
    client_host = conn.client.host if conn.client else ""
    if settings.environment == "test" and client_host == "testclient":
        return ManagementPrincipal(
            identity="local-test",
            source="development",
            groups=(),
            role="admin",
        )
    try:
        is_loopback = ip_address(client_host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise ManagementAuthError(
            status.HTTP_403_FORBIDDEN,
            "Development management access is loopback-only",
        )
    return ManagementPrincipal(
        identity="local-development",
        source="development",
        groups=(),
        role="admin",
    )


def _authenticate_proxy(
    conn: HTTPConnection,
    settings: AppSettings,
) -> ManagementPrincipal:
    client_host = conn.client.host if conn.client else ""
    try:
        client_address = ip_address(client_host)
    except ValueError:
        client_address = None
    if client_address is None or not any(
        client_address.version == network.version and client_address in network
        for network in settings.trusted_proxy_networks()
    ):
        raise ManagementAuthError(
            status.HTTP_403_FORBIDDEN,
            "Management proxy is not trusted",
        )
    identity = conn.headers.get(settings.proxy_identity_header, "").strip()
    provided = conn.headers.get(settings.proxy_secret_header, "")
    configured = settings.proxy_shared_secret
    if not identity or configured is None or not provided:
        raise ManagementAuthError(
            status.HTTP_401_UNAUTHORIZED,
            "Management authentication required",
        )
    if not secrets.compare_digest(provided, configured.get_secret_value()):
        raise ManagementAuthError(
            status.HTTP_403_FORBIDDEN,
            "Management authentication rejected",
        )
    groups = parse_groups_header(conn.headers.get(settings.proxy_groups_header))
    role = resolve_role(groups, settings)
    return ManagementPrincipal(
        identity=identity,
        source="proxy",
        groups=groups,
        role=role,
    )


def authenticate_connection(
    conn: HTTPConnection,
    settings: AppSettings,
) -> ManagementPrincipal:
    """Validate origin/CSRF policy and management credentials for HTTP or WebSocket."""

    _validate_origin_and_csrf(conn, settings)
    if settings.auth_mode == "development":
        return _authenticate_development(conn, settings)
    return _authenticate_proxy(conn, settings)


def try_authenticate_connection(
    conn: HTTPConnection,
    settings: AppSettings,
) -> ManagementPrincipal | None:
    """Attempt connection authentication and return None when unauthenticated or rejected."""

    try:
        return authenticate_connection(conn, settings)
    except ManagementAuthError:
        return None


def build_management_auth(settings: AppSettings) -> ManagementAuth:
    """Create a connection dependency bound to validated runtime settings."""

    async def require_management_auth(conn: HTTPConnection) -> ManagementPrincipal:
        try:
            principal = authenticate_connection(conn, settings)
        except ManagementAuthError as exc:
            if conn.scope.get("type") == "websocket":
                raise WebSocketException(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason=exc.detail,
                ) from exc
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        conn.state.management_principal = principal
        return principal

    return require_management_auth


def current_principal(conn: HTTPConnection) -> ManagementPrincipal:
    """Return the authenticated principal attached by management auth."""

    principal = getattr(conn.state, "management_principal", None)
    if isinstance(principal, ManagementPrincipal):
        return principal
    if conn.scope.get("type") == "websocket":
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Management authentication required",
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Management authentication required",
    )


def require_minimum_role(
    minimum_role: ManagementRole,
) -> Callable[[HTTPConnection], ManagementPrincipal]:
    """Create a FastAPI dependency requiring at least ``minimum_role``."""

    def enforce_minimum_role(conn: HTTPConnection) -> ManagementPrincipal:
        principal = current_principal(conn)
        if not has_minimum_role(principal.role, minimum_role):
            reason = f"Insufficient role: requires {minimum_role}"
            if conn.scope.get("type") == "websocket":
                raise WebSocketException(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason=reason,
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=reason,
            )
        return principal

    return enforce_minimum_role
