# ReliaForge backend

[简体中文](README_CN.md)

FastAPI runtime that loads Python ops plugins in one process, handles dependency ordering, config parsing, health snapshots, proxy authentication, and start/stop/restart controls.

Includes two minimal example plugins (`demo`, `runbook`) and the `reliaforge-scaffold` CLI. Pair it with [`reliaforge-frontend`](https://github.com/ReliaForge/reliaforge-frontend) and [`reliaforge-plugins`](https://github.com/ReliaForge/reliaforge-plugins), or read the [documentation](https://docs.reliaforge.dev/).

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
curl http://127.0.0.1:8000/api/v1/status
curl http://127.0.0.1:8000/api/v1/plugins
curl http://127.0.0.1:8000/api/v1/plugins/demo/greeting
curl http://127.0.0.1:8000/api/v1/plugins/runbook/preview
```

`.env.example` preconfigures CORS for local frontend dev on `http://127.0.0.1:5530`.

## Create a plugin

```bash
reliaforge-scaffold sample_tool --destination ./local-plugins
RELIAFORGE_PLUGIN_PATHS=./local-plugins reliaforge
```

Generates `manifest.json`, Pydantic settings, lifecycle hooks, a FastAPI router, and a pytest file. See [Plugin development](docs/plugin-development.md).

## Main API endpoints

- `GET /api/v1/status` - backend and plugin summary
- `GET /api/v1/live` - liveness probe
- `GET /api/v1/ready` - readiness probe
- `GET /api/v1/plugins` - plugin list
- `GET /api/v1/plugins/{plugin_id}` - plugin detail
- `GET /api/v1/plugins/{plugin_id}/ui/{asset_path}` - plugin ESM assets
- `POST /api/v1/plugins/{plugin_id}/start`
- `POST /api/v1/plugins/{plugin_id}/stop`
- `POST /api/v1/plugins/{plugin_id}/restart`

Probe and catalog routes are read-only. Plugin routes and start/stop/restart require operator auth (loopback-only dev mode locally, trusted reverse proxy + shared secret in production). See [Development](docs/development.md) and [Architecture](docs/architecture.md).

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
