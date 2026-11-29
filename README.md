# ReliaForge backend

[简体中文](README_CN.md)

FastAPI runtime that loads Python ops plugins in one process, handles dependency ordering, config parsing, health snapshots, proxy authentication with 3-tier RBAC, and start/stop/restart controls.

Includes two minimal example plugins (`demo`, and `runbook` with `ui_mode: "schema"` runbook actions) and the `reliaforge-scaffold` CLI. Pair it with [`reliaforge-frontend`](https://github.com/ReliaForge/reliaforge-frontend) and [`reliaforge-plugins`](https://github.com/ReliaForge/reliaforge-plugins), or read the [documentation](https://docs.reliaforge.dev/).

## Quick start

Requires Python 3.11+.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
reliaforge
```

On Windows PowerShell, activate with `.venv\Scripts\Activate.ps1`. Default bind address is `127.0.0.1:8000`.

Test the local server:

```bash
curl http://127.0.0.1:8000/api/v1/me
curl http://127.0.0.1:8000/api/v1/status
curl http://127.0.0.1:8000/api/v1/plugins
curl http://127.0.0.1:8000/api/v1/plugins/demo/greeting
curl http://127.0.0.1:8000/api/v1/plugins/runbook/preview
curl http://127.0.0.1:8000/api/v1/plugins/runbook/spec
```

`.env.example` preconfigures CORS for local frontend dev on `http://127.0.0.1:5530`.

## Create a plugin

```bash
reliaforge-scaffold sample_tool --destination ./local-plugins
reliaforge-scaffold ops_runbook --ui-mode schema --destination ./local-plugins
RELIAFORGE_PLUGIN_PATHS=./local-plugins reliaforge
```

The default template generates `manifest.json`, Pydantic settings, lifecycle hooks, a FastAPI router, and a pytest file. Pass `--ui-mode schema` to generate a zero-frontend `reliaforge.runbooks` plugin (`actions.py` plus auto-generated `/spec`, `/actions/{action_id}/preview|execute`, and SSE `/runs/{run_id}/stream` routes). See [Plugin development](docs/plugin-development.md).

## Main API endpoints

- `GET /api/v1/me` - authenticated operator identity, auth source, groups, and resolved RBAC role (`viewer`, `operator`, `admin`)
- `GET /api/v1/status` - backend and plugin summary
- `GET /api/v1/live` - liveness probe
- `GET /api/v1/ready` - readiness probe
- `GET /api/v1/plugins` - plugin list
- `GET /api/v1/plugins/{plugin_id}` - plugin detail
- `GET /api/v1/plugins/{plugin_id}/ui/{asset_path}` - plugin ESM assets
- `GET /api/v1/plugins/{plugin_id}/spec` - schema-driven runbook specification for `ui_mode: "schema"` plugins (including the bundled `runbook` plugin)
- `POST /api/v1/plugins/{plugin_id}/start`
- `POST /api/v1/plugins/{plugin_id}/stop`
- `POST /api/v1/plugins/{plugin_id}/restart`

Probe and catalog routes are read-only. `GET /api/v1/me`, plugin routes, UI assets, and lifecycle writes require management auth (loopback-only dev mode locally; trusted reverse proxy + shared secret in production). In proxy mode, `X-ReliaForge-Groups` resolves 3-tier RBAC (`viewer` < `operator` < `admin` via `RELIAFORGE_RBAC_OPERATOR_GROUPS` and `RELIAFORGE_RBAC_ADMIN_GROUPS`); `/start`, `/stop`, and `/restart` require `admin`, and catalog `available_actions` are filtered to the caller's role. See [Development](docs/development.md) and [Architecture](docs/architecture.md).

## Verification

```bash
uv sync --all-extras --frozen --default-index https://pypi.org/simple
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run python -m compileall -q reliaforge scripts
uv run coverage erase
uv run coverage run -m pytest
uv run coverage report
uv build
uv run twine check dist/*
uv export --quiet --all-extras --frozen --no-emit-project --no-hashes --output-file audit-requirements.txt
uv run pip-audit --strict --requirement audit-requirements.txt
uv run python scripts/check_open_source_hygiene.py .
```

MIT License. See [LICENSE](LICENSE).
