"""Tests for plugin ESM UI asset serving, lazy hashing, and SPA console hosting."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from reliaforge.app import create_app
from reliaforge.config import AppSettings
from reliaforge.scaffold import scaffold_plugin


def _scaffold_esm_plugin(
    tmp_path: Path,
    plugin_id: str = "esm_plugin",
    *,
    create_entry: bool = True,
    create_style: bool = True,
) -> Path:
    plugin_dir = scaffold_plugin(plugin_id, tmp_path)
    manifest_path = plugin_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["frontend"] = {
        "category": "Infrastructure",
        "ui_mode": "esm",
        "nav": [{"label": "Workspace", "label_zh": "工作台", "path": "", "order": 10}],
        "provides_themes": ["custom-theme"],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    dist_dir = plugin_dir / "ui" / "dist"
    dist_dir.mkdir(parents=True)
    if create_entry:
        (dist_dir / "entry.js").write_text(
            "export default { apiVersion: 'v1' };\n", encoding="utf-8"
        )
    if create_style:
        (dist_dir / "style.css").write_text(".esm { color: #0f0; }\n", encoding="utf-8")
    return plugin_dir


def test_frontend_view_computes_lazy_hashes_and_tolerates_missing_bundle(tmp_path: Path) -> None:
    plugin_dir = _scaffold_esm_plugin(tmp_path, "ui_hash")
    missing_dir = _scaffold_esm_plugin(
        tmp_path,
        "ui_missing",
        create_entry=False,
        create_style=False,
    )
    assert (missing_dir / "manifest.json").is_file()

    settings = AppSettings(
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_paths=str(tmp_path),
        plugin_entry_points=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        view = client.get("/api/v1/plugins/ui_hash").json()
        entry_bytes = (plugin_dir / "ui" / "dist" / "entry.js").read_bytes()
        style_bytes = (plugin_dir / "ui" / "dist" / "style.css").read_bytes()
        expected_entry_hash = hashlib.sha256(entry_bytes).hexdigest()[:12]
        expected_style_hash = hashlib.sha256(style_bytes).hexdigest()[:12]

        assert view["frontend"]["ui_mode"] == "esm"
        assert view["frontend"]["entry_url"] == (
            f"/api/v1/plugins/ui_hash/ui/entry.js?v={expected_entry_hash}"
        )
        assert view["frontend"]["style_url"] == (
            f"/api/v1/plugins/ui_hash/ui/style.css?v={expected_style_hash}"
        )

        # Updating entry.js invalidates the (st_mtime_ns, st_size) cache lazily.
        new_entry = b"export default { apiVersion: 'v1', updated: true };\n"
        (plugin_dir / "ui" / "dist" / "entry.js").write_bytes(new_entry)
        updated_hash = hashlib.sha256(new_entry).hexdigest()[:12]
        updated_view = client.get("/api/v1/plugins/ui_hash").json()
        assert updated_view["frontend"]["entry_url"] == (
            f"/api/v1/plugins/ui_hash/ui/entry.js?v={updated_hash}"
        )

        missing_view = client.get("/api/v1/plugins/ui_missing").json()
        assert missing_view["state"] == "running"
        assert missing_view["frontend"]["entry_url"] is None
        assert missing_view["frontend"]["style_url"] is None


def test_ui_asset_route_enforces_auth_allowlist_mime_cache_and_traversal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_dir = _scaffold_esm_plugin(tmp_path, "esm_assets")
    dist_dir = plugin_dir / "ui" / "dist"
    (dist_dir / "chunks").mkdir()
    (dist_dir / "chunks" / "part.mjs").write_text("export const x = 1;\n", encoding="utf-8")
    (dist_dir / "icon.svg").write_text("<svg></svg>", encoding="utf-8")
    (dist_dir / "font.woff2").write_bytes(b"wOF2")
    (dist_dir / "entry.js.map").write_text('{"version":3}', encoding="utf-8")
    (dist_dir / "secret.py").write_text("VALUE = 'placeholder-value'\n", encoding="utf-8")
    (tmp_path / "outside.js").write_text("console.log('outside');\n", encoding="utf-8")

    # Symlink test (uses real symlink if permitted by OS, else simulates escape check cleanly).
    symlink_target = tmp_path / "outside.js"
    symlink_path = dist_dir / "escaped.js"
    created_real_symlink = False
    try:
        symlink_path.symlink_to(symlink_target)
        created_real_symlink = True
    except OSError:
        pass

    dev_settings = AppSettings(
        environment="development",
        host="127.0.0.1",
        auth_mode="development",
        plugin_paths=str(tmp_path),
        plugin_entry_points=False,
    )
    with TestClient(create_app(dev_settings), client=("127.0.0.1", 50000)) as client:
        entry_resp = client.get("/api/v1/plugins/esm_assets/ui/entry.js")
        assert entry_resp.status_code == 200
        assert entry_resp.headers["content-type"] == "text/javascript; charset=utf-8"
        assert entry_resp.headers["x-content-type-options"] == "nosniff"
        assert entry_resp.headers["cache-control"] == "no-cache"

        style_resp = client.get("/api/v1/plugins/esm_assets/ui/style.css")
        assert style_resp.status_code == 200
        assert style_resp.headers["content-type"] == "text/css; charset=utf-8"

        assert client.get("/api/v1/plugins/esm_assets/ui/chunks/part.mjs").status_code == 200
        assert client.get("/api/v1/plugins/esm_assets/ui/icon.svg").status_code == 200
        assert client.get("/api/v1/plugins/esm_assets/ui/font.woff2").status_code == 200
        assert client.get("/api/v1/plugins/esm_assets/ui/entry.js.map").status_code == 200

        assert client.get("/api/v1/plugins/esm_assets/ui/secret.py").status_code == 404
        assert client.get("/api/v1/plugins/esm_assets/ui/%2e%2e/plugin.py").status_code == 404
        assert client.get("/api/v1/plugins/esm_assets/ui/..\\plugin.py").status_code == 404
        assert client.get("/api/v1/plugins/demo/ui/entry.js").status_code == 404
        assert client.get("/api/v1/plugins/unknown/ui/entry.js").status_code == 404

        if created_real_symlink:
            assert client.get("/api/v1/plugins/esm_assets/ui/escaped.js").status_code == 404

    if not created_real_symlink:
        from reliaforge.assets import resolve_safe_file

        original_is_symlink = Path.is_symlink
        original_resolve = Path.resolve

        def fake_is_symlink(path_obj: Path) -> bool:
            if path_obj.name == "fake_escape.js":
                return True
            return original_is_symlink(path_obj)

        def fake_resolve(path_obj: Path, strict: bool = False) -> Path:
            if path_obj.name == "fake_escape.js":
                return tmp_path.resolve() / "outside.js"
            return original_resolve(path_obj, strict=strict)

        monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        monkeypatch.setattr(Path, "resolve", fake_resolve)
        assert resolve_safe_file(dist_dir, "fake_escape.js") is None

    shared_value = "test-proxy-value-with-at-least-32-chars"
    prod_settings = AppSettings(
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_paths=str(tmp_path),
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr(shared_value),
        proxy_trusted_networks=["127.0.0.0/8"],
    )
    auth_headers = {
        prod_settings.proxy_identity_header: "operator",
        prod_settings.proxy_secret_header: shared_value,
    }
    entry_hash = hashlib.sha256((dist_dir / "entry.js").read_bytes()).hexdigest()[:12]
    with TestClient(create_app(prod_settings), client=("127.0.0.1", 50000)) as prod_client:
        # Asset route is protected by management_auth.
        assert prod_client.get("/api/v1/plugins/esm_assets/ui/entry.js").status_code == 401
        # Sourcemaps are rejected in production.
        assert (
            prod_client.get(
                "/api/v1/plugins/esm_assets/ui/entry.js.map",
                headers=auth_headers,
            ).status_code
            == 404
        )
        matching = prod_client.get(
            f"/api/v1/plugins/esm_assets/ui/entry.js?v={entry_hash}",
            headers=auth_headers,
        )
        assert matching.status_code == 200
        assert matching.headers["cache-control"] == "private, max-age=31536000, immutable"

        mismatched = prod_client.get(
            "/api/v1/plugins/esm_assets/ui/entry.js?v=stalehash1234",
            headers=auth_headers,
        )
        assert mismatched.status_code == 200
        assert mismatched.headers["cache-control"] == "no-cache"

        no_query = prod_client.get(
            "/api/v1/plugins/esm_assets/ui/entry.js",
            headers=auth_headers,
        )
        assert no_query.status_code == 200
        assert no_query.headers["cache-control"] == "no-cache"


def test_production_precomputes_ui_hashes_and_handles_symlink_loop_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reliaforge.assets import resolve_safe_file

    plugin_dir = _scaffold_esm_plugin(tmp_path, "prod_cached")
    dist_dir = plugin_dir / "ui" / "dist"
    initial_bytes = (dist_dir / "entry.js").read_bytes()
    initial_hash = hashlib.sha256(initial_bytes).hexdigest()[:12]

    prod_settings = AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_paths=str(tmp_path),
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr("test-proxy-value-with-at-least-32-chars"),
        proxy_trusted_networks=["127.0.0.0/8"],
    )
    app = create_app(prod_settings)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # Mutate entry.js after validate(); production view keeps precomputed hash without stat.
        (dist_dir / "entry.js").write_bytes(b"export default { modified: true };\n")
        monkeypatch.setattr(
            Path,
            "stat",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("production get_view must not stat UI bundles")
            ),
        )
        view = client.get("/api/v1/plugins/prod_cached").json()
        assert view["frontend"]["entry_url"] == (
            f"/api/v1/plugins/prod_cached/ui/entry.js?v={initial_hash}"
        )

    def raise_symlink_loop(path_obj: Path, strict: bool = False) -> Path:
        if path_obj.name == "loop.js":
            raise RuntimeError("Symlink loop from loop.js")
        return path_obj

    monkeypatch.undo()
    monkeypatch.setattr(Path, "resolve", raise_symlink_loop)
    assert resolve_safe_file(dist_dir, "loop.js") is None


def test_console_dir_serves_spa_and_blocks_api_or_traversal_fallbacks(tmp_path: Path) -> None:
    console_dir = tmp_path / "console"
    assets_dir = console_dir / "assets"
    assets_dir.mkdir(parents=True)
    (console_dir / "index.html").write_text("<html><body>Console</body></html>", encoding="utf-8")
    (assets_dir / "main-abc12345.js").write_text("console.log('app');", encoding="utf-8")
    (assets_dir / "unhashed.js").write_text("console.log('unhashed');", encoding="utf-8")
    (tmp_path / "host-secret.txt").write_text("top-secret", encoding="utf-8")

    prod_settings = AppSettings(
        _env_file=None,
        environment="production",
        host="0.0.0.0",
        auth_mode="proxy",
        plugin_entry_points=False,
        proxy_shared_secret=SecretStr("test-proxy-value-with-at-least-32-chars"),
        proxy_trusted_networks=["127.0.0.0/8"],
        console_dir=str(console_dir),
    )
    with TestClient(create_app(prod_settings), client=("127.0.0.1", 50000)) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert root_resp.headers["content-type"] == "text/html; charset=utf-8"
        assert root_resp.headers["cache-control"] == "no-cache"
        assert root_resp.headers["x-content-type-options"] == "nosniff"
        assert "Console" in root_resp.text

        asset_resp = client.get("/assets/main-abc12345.js")
        assert asset_resp.status_code == 200
        assert asset_resp.headers["content-type"] == "text/javascript; charset=utf-8"
        assert asset_resp.headers["cache-control"] == "public, max-age=31536000, immutable"

        unhashed_resp = client.get("/assets/unhashed.js")
        assert unhashed_resp.status_code == 200
        assert unhashed_resp.headers["cache-control"] == "no-cache"

        spa_route = client.get("/p/kubernetes/pods")
        assert spa_route.status_code == 200
        assert "Console" in spa_route.text

        trailing_spa_route = client.get("/p/runbook/")
        assert trailing_spa_route.status_code == 200
        assert "Console" in trailing_spa_route.text

        assert client.get("/assets/").status_code == 404
        assert client.get("/assets/missing.js").status_code == 404
        assert client.get("/api/v1/does-not-exist").status_code == 404
        assert client.get("/api/unknown").status_code == 404
        assert client.get("/api/v1/plugins/", follow_redirects=False).status_code == 307
        assert client.get("/api/v1/plugins/runbook/stop").status_code == 405
        assert client.get("/api/v1/openapi.json").status_code == 404
        assert client.get("/%2e%2e/host-secret.txt").status_code == 404
        assert client.post("/p/kubernetes/pods").status_code == 405

    empty_console = tmp_path / "empty-console"
    empty_console.mkdir()
    dev_settings = AppSettings(
        _env_file=None,
        environment="test",
        host="127.0.0.1",
        auth_mode="development",
        plugin_entry_points=False,
        console_dir=str(empty_console),
    )
    with TestClient(create_app(dev_settings)) as dev_client:
        assert dev_client.get("/").status_code == 404
        openapi = dev_client.get("/api/v1/openapi.json").json()
        assert "/{spa_path:path}" not in openapi["paths"]
        ui_response_content = openapi["paths"]["/api/v1/plugins/{plugin_id}/ui/{asset_path}"][
            "get"
        ]["responses"]["200"].get("content", {})
        assert "application/json" not in ui_response_content
        assert "FrontendView" in openapi["components"]["schemas"]
        assert "optional" in openapi["components"]["schemas"]["PluginDependency"]["properties"]
