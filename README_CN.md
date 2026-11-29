# ReliaForge 后端

[English](README.md)

基于 FastAPI 的单进程插件运行时，负责加载 Python 运维插件、按依赖顺序初始化、解析环境变量配置、输出健康快照、校验反向代理鉴权与三层 RBAC，并提供插件启停接口。

内置两个最小示例插件（`demo` 以及启用 `ui_mode: "schema"` 的 `runbook`）以及脚手架命令 `reliaforge-scaffold`。可搭配 [`reliaforge-frontend`](https://github.com/ReliaForge/reliaforge-frontend) 与 [`reliaforge-plugins`](https://github.com/ReliaForge/reliaforge-plugins) 使用，详见[在线文档](https://docs.reliaforge.dev/zh/)。

## 快速开始

需要 Python 3.11+。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
reliaforge
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1` 激活虚拟环境。默认监听 `127.0.0.1:8000`。

验证本地接口：

```bash
curl http://127.0.0.1:8000/api/v1/me
curl http://127.0.0.1:8000/api/v1/status
curl http://127.0.0.1:8000/api/v1/plugins
curl http://127.0.0.1:8000/api/v1/plugins/demo/greeting
curl http://127.0.0.1:8000/api/v1/plugins/runbook/preview
curl http://127.0.0.1:8000/api/v1/plugins/runbook/spec
```

`.env.example` 已默认放行前端本地开发地址 `http://127.0.0.1:5530`。

## 创建插件

```bash
reliaforge-scaffold sample_tool --destination ./local-plugins
reliaforge-scaffold ops_runbook --ui-mode schema --destination ./local-plugins
RELIAFORGE_PLUGIN_PATHS=./local-plugins reliaforge
```

默认模板会生成 `manifest.json`、Pydantic 配置类、启停钩子、FastAPI 路由和单测文件。传入 `--ui-mode schema` 可生成零前端的 `reliaforge.runbooks` 插件（包含 `actions.py` 及自动生成的 `/spec`、`/actions/{action_id}/preview|execute` 和 SSE `/runs/{run_id}/stream` 接口）。详见[插件开发指南](docs/zh/plugin-development.md)。

## 主要 API

- `GET /api/v1/me` - 当前认证操作者身份、认证来源、组列表与解析后的 RBAC 角色（`viewer`、`operator`、`admin`）
- `GET /api/v1/status` - 后端与插件状态摘要
- `GET /api/v1/live` - 存活探针
- `GET /api/v1/ready` - 就绪探针
- `GET /api/v1/plugins` - 插件列表
- `GET /api/v1/plugins/{plugin_id}` - 插件详情
- `GET /api/v1/plugins/{plugin_id}/ui/{asset_path}` - 插件前端 ESM 资源
- `GET /api/v1/plugins/{plugin_id}/spec` - `ui_mode: "schema"` 插件的运维手册规范（包括内置 `runbook` 插件）
- `POST /api/v1/plugins/{plugin_id}/start`
- `POST /api/v1/plugins/{plugin_id}/stop`
- `POST /api/v1/plugins/{plugin_id}/restart`

探针与插件列表只读；`GET /api/v1/me`、插件路由、UI 资产及启停操作需要管理认证（本地仅回环地址允许免认证开发模式；生产环境使用可信反向代理加共享密钥）。代理模式下通过 `X-ReliaForge-Groups` 解析三层 RBAC（`viewer` < `operator` < `admin`，由 `RELIAFORGE_RBAC_OPERATOR_GROUPS` 与 `RELIAFORGE_RBAC_ADMIN_GROUPS` 配置）；`/start`、`/stop`、`/restart` 需要 `admin` 角色，且目录接口返回的 `available_actions` 会按调用方角色过滤。详见[开发说明](docs/zh/development.md)与[架构说明](docs/zh/architecture.md)。

## 验证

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

MIT License，详见 [LICENSE](LICENSE)。
