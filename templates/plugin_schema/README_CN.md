# {{plugin_name}}

[English](README.md)

这是一个由 Schema 驱动的 Python 运维手册插件，无需编写自定义前端代码即可提供带类型约束的运维操作。

## 运行并查看 Schema

在后端目录中，把 `RELIAFORGE_PLUGIN_PATHS` 设为存放本插件的父目录，再重启后端。
本地开发时，可以查看生成的运维手册规格：

```bash
curl --fail http://127.0.0.1:8000/api/v1/plugins/{{plugin_id}}/spec
```

使用默认操作时，`GET /spec` 会返回 `diagnostics.check` 与 `pool.refresh`，包含 JSON Schema、RBAC 最低角色要求及近期执行记录：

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

插件已停止时返回 HTTP `503`。生产环境中，预览或执行运维操作前需要先通过部署代理完成身份验证。

## 加入自己的操作

[插件教程](https://github.com/ReliaForge/reliaforge-backend/blob/main/docs/zh/plugin-development.md)介绍了
ReliaForge 插件的生命周期、配置和能力声明。修改当前 Schema 运维手册插件时：

- 保持目录名和 Manifest 中的 ID 都为 `{{plugin_id}}`，并将 `frontend.ui_mode` 保持为 `"schema"`。
- 在 `actions.py` 中定义 Pydantic v2 参数模型以及 `@registry.action(...)` 异步处理函数。
- 使用 `ctx.log(...)` 输出结构化进度日志，使 `execute` 和实时 SSE `/runs/{run_id}/stream` 自动生效。
- 在 `settings.py` 中定义配置项，并通过 `ctx.plugin.context.get_settings(...)` 读取。
- 若在 `plugin.py` 中创建了自定义客户端或后台任务，请在 `_on_stop()` 中释放它们。
- 密钥放在部署配置中，不要写进代码、默认值、参数 Schema 或日志。

## 测试插件

安装 `pytest` 和 `pytest-asyncio` 后，在插件目录中运行：

```bash
python -m pytest tests/test_plugin.py
```
