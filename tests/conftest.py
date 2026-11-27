"""Shared fixtures for public backend tests."""

import pytest

from reliaforge.config import AppSettings


@pytest.fixture
def test_settings() -> AppSettings:
    """Return explicit loopback-only settings for TestClient."""

    return AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
        enabled_plugins=[],
        disabled_plugins=[],
        console_dir="",
    )
