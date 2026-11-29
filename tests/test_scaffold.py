"""New-developer path from scaffold to discovered running plugin."""

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import reliaforge.scaffold as scaffold_module
from reliaforge.app import create_app
from reliaforge.config import AppSettings
from reliaforge.plugins.manager import PluginManager
from reliaforge.scaffold import scaffold_plugin


async def test_scaffolded_plugin_is_discovered_and_started(tmp_path: Path) -> None:
    plugin_id = "sample_tool"
    output = scaffold_plugin(plugin_id, tmp_path)
    assert output.name == plugin_id
    assert (output / "manifest.json").is_file()
    starter_test = (output / "tests" / "test_plugin.py").read_text(encoding="utf-8")
    assert "@pytest.mark.asyncio" in starter_test
    assert "pytest-asyncio" in (output / "README.md").read_text(encoding="utf-8")

    manager = PluginManager((tmp_path,), 5.0, 1.0)
    manager.discover()
    manager.validate()
    await manager.start_all()
    view = manager.get_view(plugin_id)
    assert view.state == "running"
    assert view.health.status == "healthy"
    assert view.capabilities == ["sample_tool.message"]
    await manager.stop_all()


async def test_scaffolded_schema_plugin_is_discovered_started_and_executable(
    tmp_path: Path,
) -> None:
    plugin_id = "ops_schema_tool"
    output = scaffold_plugin(plugin_id, tmp_path, ui_mode="schema")
    assert output.name == plugin_id
    for expected in (
        "manifest.json",
        "__init__.py",
        "plugin.py",
        "actions.py",
        "settings.py",
        "README.md",
        "README_CN.md",
        "tests/test_plugin.py",
    ):
        assert (output / expected).is_file()

    manager = PluginManager((tmp_path,), 5.0, 1.0)
    manager.discover()
    manager.validate()
    await manager.start_all()
    view = manager.get_view(plugin_id)
    assert view.state == "running"
    assert view.health.status == "healthy"
    assert view.frontend.ui_mode == "schema"
    assert len(view.frontend.nav) == 1
    assert view.frontend.nav[0].section == "operations"
    await manager.stop_all()


def test_scaffolded_schema_plugin_spec_and_execute(tmp_path: Path) -> None:
    plugin_id = "cli_schema_ops"
    scaffold_module.main([plugin_id, "--destination", str(tmp_path), "--ui-mode", "schema"])
    settings = AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_paths=str(tmp_path),
        plugin_entry_points=False,
        enabled_plugins=[plugin_id],
    )
    with TestClient(create_app(settings)) as client:
        spec = client.get(f"/api/v1/plugins/{plugin_id}/spec")
        assert spec.status_code == 200
        action_ids = [item["id"] for item in spec.json()["actions"]]
        assert action_ids == ["diagnostics.check", "pool.refresh"]

        preview = client.post(
            f"/api/v1/plugins/{plugin_id}/actions/pool.refresh/preview",
            json={"params": {"pool": "background", "dry_run": False}},
        )
        assert preview.status_code == 200
        executed = client.post(
            f"/api/v1/plugins/{plugin_id}/actions/pool.refresh/execute",
            json={"token": preview.json()["token"]},
        )
        assert executed.status_code == 200
        assert executed.json()["status"] == "succeeded"
        assert executed.json()["result"]["pool"] == "background"


@pytest.mark.parametrize("ui_mode", ["none", "schema"])
def test_scaffolded_starter_runs_under_pytest_asyncio_strict(
    tmp_path: Path,
    ui_mode: str,
) -> None:
    plugin_id = f"strict_starter_{ui_mode}"
    output = scaffold_plugin(plugin_id, tmp_path, ui_mode=ui_mode)  # type: ignore[arg-type]
    strict_config = tmp_path / f"strict-pytest-{ui_mode}.ini"
    strict_config.write_text("[pytest]\nasyncio_mode = strict\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--strict-markers",
            "-W",
            "error",
            "-c",
            str(strict_config),
            str(output / "tests" / "test_plugin.py"),
        ],
        cwd=output,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_scaffold_rejects_invalid_identity_ui_mode_and_overwrite(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported ui_mode"):
        scaffold_plugin("valid_id", tmp_path, ui_mode="esm")  # type: ignore[arg-type]
    with pytest.raises(SystemExit) as cli_exit:
        scaffold_module.main(["valid_id", "--destination", str(tmp_path), "--ui-mode", "esm"])
    assert cli_exit.value.code != 0

    with pytest.raises(ValueError):
        scaffold_plugin("Invalid Name", tmp_path)
    scaffold_plugin("sample_tool", tmp_path)
    with pytest.raises(FileExistsError):
        scaffold_plugin("sample_tool", tmp_path)


def test_scaffold_failure_leaves_destination_retriable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_copy = scaffold_module._copy_template

    def fail_after_copy(
        source: Path,
        output: Path,
        plugin_id: str,
        plugin_name: str,
    ) -> None:
        original_copy(source, output, plugin_id, plugin_name)
        raise RuntimeError("specialization failed")

    monkeypatch.setattr(scaffold_module, "_copy_template", fail_after_copy)
    with pytest.raises(RuntimeError, match="specialization failed"):
        scaffold_plugin("sample_tool", tmp_path)
    assert not (tmp_path / "sample_tool").exists()

    monkeypatch.setattr(scaffold_module, "_copy_template", original_copy)
    assert scaffold_plugin("sample_tool", tmp_path).is_dir()


def test_scaffold_packaged_template_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout_template = Path(scaffold_module.__file__).parents[1] / "templates" / "plugin_schema"

    class _FakeTraversable:
        def joinpath(self, name: str) -> Path:
            assert name == "plugin_schema_template"
            return checkout_template

    original_is_dir = Path.is_dir

    def _hide_checkout_template(path_obj: Path) -> bool:
        if path_obj == checkout_template:
            return False
        return original_is_dir(path_obj)

    monkeypatch.setattr(Path, "is_dir", _hide_checkout_template)
    monkeypatch.setattr(scaffold_module, "files", lambda _pkg: _FakeTraversable())

    output = scaffold_plugin("packaged_schema", tmp_path, ui_mode="schema")
    assert (output / "actions.py").is_file()
    assert (output / "manifest.json").is_file()
