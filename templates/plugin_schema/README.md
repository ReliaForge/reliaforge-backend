# {{plugin_name}}

[简体中文](README_CN.md)

This schema-driven Python runbook plugin exposes typed operational actions without custom frontend code.

## Run it and inspect the schema

From the backend directory, set `RELIAFORGE_PLUGIN_PATHS` to the parent containing this plugin,
then restart the backend. In local development, inspect the generated runbook specification:

```bash
curl --fail http://127.0.0.1:8000/api/v1/plugins/{{plugin_id}}/spec
```

With the default actions, `GET /spec` lists `diagnostics.check` and `pool.refresh` along with their
JSON Schemas, RBAC minimum roles, and recent runs:

```json
{
  "plugin_id": "{{plugin_id}}",
  "title": "{{plugin_name}}",
  "actions": [
    {"id": "diagnostics.check", "risk": "safe", "minimum_role": "viewer", "confirm": false},
    {"id": "pool.refresh", "risk": "reversible", "minimum_role": "operator", "confirm": true}
  ]
}
```

A stopped plugin returns HTTP `503`. In production, authenticate through the deployment's proxy
before previewing or executing runbook actions.

## Add your own action

The [plugin tutorial](https://github.com/ReliaForge/reliaforge-backend/blob/main/docs/plugin-development.md)
explains ReliaForge plugin lifecycles, settings, and capabilities. For this schema runbook plugin:

- Keep the directory name and manifest ID as `{{plugin_id}}`, and keep `frontend.ui_mode` as `"schema"`.
- Define Pydantic v2 parameter models and `@registry.action(...)` async handlers inside `actions.py`.
- Emit structured progress with `ctx.log(...)` so both `execute` and live SSE `/runs/{run_id}/stream` work automatically.
- Keep settings in `settings.py` and read them via `ctx.plugin.context.get_settings(...)`.
- Release any custom clients or background tasks in `_on_stop()` inside `plugin.py`.
- Keep secrets in deployment configuration and out of code, default values, parameters schemas, and logs.

## Test the plugin

With `pytest` and `pytest-asyncio` installed, run this from the plugin directory:

```bash
python -m pytest tests/test_plugin.py
```
