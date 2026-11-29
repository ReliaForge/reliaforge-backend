"""Starter behavior tests for {{plugin_name}}."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reliaforge.app import create_app
from reliaforge.config import AppSettings
from reliaforge.plugins.manager import PluginManager


@pytest.mark.asyncio
async def test_generated_plugin_starts_and_reports_healthy() -> None:
    root = Path(__file__).parents[2]
    manager = PluginManager((root,), 5.0, 1.0)
    manager.discover()
    manager.validate()
    try:
        await manager.start_all()
        view = manager.get_view("{{plugin_id}}")
        assert view.state == "running"
        assert view.health.status == "healthy"
        assert view.frontend.ui_mode == "schema"
    finally:
        await manager.stop_all()


def test_generated_schema_runbook_spec_preview_and_execute() -> None:
    root = Path(__file__).parents[2]
    settings = AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_paths=str(root),
        plugin_entry_points=False,
        enabled_plugins=["{{plugin_id}}"],
    )
    with TestClient(create_app(settings)) as client:
        spec = client.get("/api/v1/plugins/{{plugin_id}}/spec")
        assert spec.status_code == 200
        action_ids = [item["id"] for item in spec.json()["actions"]]
        assert "diagnostics.check" in action_ids

        preview = client.post(
            "/api/v1/plugins/{{plugin_id}}/actions/diagnostics.check/preview",
            json={"params": {"target": "primary", "mode": "quick"}},
        )
        assert preview.status_code == 200
        confirmation = preview.json()["token"]

        executed = client.post(
            "/api/v1/plugins/{{plugin_id}}/actions/diagnostics.check/execute",
            json={"token": confirmation},
        )
        assert executed.status_code == 200
        assert executed.json()["status"] == "succeeded"
        assert executed.json()["result"]["target"] == "primary"
