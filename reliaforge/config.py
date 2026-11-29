"""Runtime configuration with production-safe authentication defaults."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MINIMUM_PROXY_SECRET_LENGTH = 32
PROXY_SECRET_PLACEHOLDERS = {
    "change-me",
    "placeholder",
    "replace-me",
    "replace-with-a-random-value",
}


def _dedupe_non_empty_strings(items: Iterable[object]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("RBAC group entries must be strings")
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def parse_group_values(raw: object) -> tuple[str, ...]:
    """Parse comma-separated, JSON array, or sequence RBAC group values."""

    if raw is None:
        return ()
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return ()
        if stripped.startswith("["):
            try:
                parsed: object = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError("RBAC group list must be valid JSON") from exc
            if not isinstance(parsed, list):
                raise ValueError("RBAC group list must be a JSON array")
            return _dedupe_non_empty_strings(parsed)
        return _dedupe_non_empty_strings(stripped.split(","))
    if isinstance(raw, (list, tuple, set, frozenset)):
        return _dedupe_non_empty_strings(raw)
    raise ValueError("RBAC group configuration must be a string or sequence of strings")


class AppSettings(BaseSettings):
    """Validated settings for one ReliaForge process."""

    model_config = SettingsConfigDict(
        env_prefix="RELIAFORGE_",
        env_file=".env",
        extra="ignore",
    )

    environment: Literal["development", "test", "production"] = "development"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    auth_mode: Literal["development", "proxy"] = "development"
    proxy_identity_header: str = "X-ReliaForge-Identity"
    proxy_secret_header: str = "X-ReliaForge-Proxy-Secret"
    proxy_groups_header: str = "X-ReliaForge-Groups"
    proxy_shared_secret: SecretStr | None = Field(default=None, repr=False)
    proxy_trusted_networks: list[str] = Field(default_factory=list)
    rbac_operator_groups: Annotated[tuple[str, ...], NoDecode] = ()
    rbac_admin_groups: Annotated[tuple[str, ...], NoDecode] = ()
    cors_origins: list[str] = Field(default_factory=list)
    trusted_origins: list[str] = Field(default_factory=list)
    plugin_paths: str = ""
    plugin_entry_points: bool = True
    enabled_plugins: list[str] = Field(default_factory=list)
    disabled_plugins: list[str] = Field(default_factory=list)
    console_dir: str = ""
    plugin_operation_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    app_startup_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    shutdown_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    event_handler_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    @field_validator("rbac_operator_groups", "rbac_admin_groups", mode="before")
    @classmethod
    def _validate_rbac_groups(cls, value: object) -> tuple[str, ...]:
        return parse_group_values(value)

    @model_validator(mode="after")
    def validate_auth_boundary(self) -> Self:
        """Reject configurations that could expose anonymous management operations."""

        try:
            bind_address = ip_address(self.host)
        except ValueError as exc:
            raise ValueError("host must be an IP address") from exc

        self._validate_development_auth(bind_address.is_loopback)
        self._validate_proxy_auth()
        self._validate_explicit_origins(self.cors_origins, "CORS")
        self._validate_explicit_origins(self.trusted_origins, "trusted")
        return self

    def _validate_development_auth(self, is_loopback: bool) -> None:
        if self.auth_mode != "development":
            return
        if self.environment not in {"development", "test"}:
            raise ValueError("production requires proxy authentication")
        if not is_loopback:
            raise ValueError("development authentication requires a loopback host")

    def _validate_proxy_auth(self) -> None:
        if self.auth_mode != "proxy":
            return
        self._validate_proxy_secret()
        self._validate_proxy_headers()
        self._validate_proxy_networks()

    def _validate_proxy_secret(self) -> None:
        if self.proxy_shared_secret is None:
            raise ValueError("proxy authentication requires an injected shared secret")
        secret_value = self.proxy_shared_secret.get_secret_value()
        if any(not 33 <= ord(character) <= 126 for character in secret_value):
            raise ValueError("proxy shared secret must use printable ASCII without spaces")
        if (
            len(secret_value) < MINIMUM_PROXY_SECRET_LENGTH
            or secret_value.strip().lower() in PROXY_SECRET_PLACEHOLDERS
        ):
            raise ValueError("proxy authentication requires a strong injected shared secret")

    def _validate_proxy_headers(self) -> None:
        identity_header = self.proxy_identity_header.strip()
        secret_header = self.proxy_secret_header.strip()
        groups_header = self.proxy_groups_header.strip()
        if not identity_header or not secret_header or not groups_header:
            raise ValueError("proxy authentication headers must be non-empty")
        if identity_header.lower() == secret_header.lower():
            raise ValueError("proxy identity and secret headers must differ")
        if groups_header.lower() in {identity_header.lower(), secret_header.lower()}:
            raise ValueError("proxy groups header must differ from identity and secret headers")

    def _validate_proxy_networks(self) -> None:
        if not self.proxy_trusted_networks:
            raise ValueError("proxy authentication requires at least one trusted network")
        try:
            networks = [ip_network(value, strict=False) for value in self.proxy_trusted_networks]
        except ValueError as exc:
            raise ValueError("proxy trusted networks must be valid IP networks") from exc
        if any(network.prefixlen == 0 for network in networks):
            raise ValueError("proxy trusted networks must not trust every address")
        if len(networks) != len(set(networks)):
            raise ValueError("proxy trusted networks must be unique")

    @staticmethod
    def _validate_explicit_origins(origins: list[str], label: str) -> None:
        for origin in origins:
            parsed = urlsplit(origin)
            if origin == "*":
                raise ValueError(f"wildcard {label} origins are not allowed")
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"{label} origins must be explicit HTTP origins")

    def trusted_proxy_networks(self) -> tuple[IPv4Network | IPv6Network, ...]:
        """Return the validated direct-peer networks trusted to inject identity headers."""

        return tuple(ip_network(value, strict=False) for value in self.proxy_trusted_networks)

    def external_plugin_paths(self) -> tuple[Path, ...]:
        """Return normalized external plugin roots without touching the filesystem."""

        if not self.plugin_paths.strip():
            return ()
        return tuple(
            Path(value).expanduser().resolve()
            for value in self.plugin_paths.split(os.pathsep)
            if value.strip()
        )
