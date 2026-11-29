# 架构

[English](../architecture.md)

FastAPI 应用提供管理 API 和插件自己的路由。一个插件管理器负责加载插件并控制其状态。

```text
FastAPI application
  -> management API
  -> plugin manager
       -> reads and validates manifests
       -> orders dependencies
       -> imports plugins
       -> initializes, starts, checks, and stops plugins
       -> records status, health, and safe errors
  -> plugin API routes -> plugin services
```

## 发现与依赖检查

管理器会先从配置目录和已安装的 `reliaforge.plugins` entry points 读取所有 `manifest.json`，再导入
Python 代码。应用 `enabled_plugins` 或 `disabled_plugins` 过滤后，管理器检查重复 ID、API 版本、
缺失或不兼容的依赖、循环依赖和重复能力名称。可选依赖（`"optional": true`）在缺失时跳过，存在时
检查版本并加入启动顺序，但不会阻塞消费方或提供方停止。任何校验错误都会停止后端启动。完整依赖图
通过后，才会按依赖顺序导入插件。

导入或构造失败会生成一条不包含原始异常文本的 `load_error` 记录。依赖该插件的插件会变成
`dependency_unavailable`。无关插件和管理 API 仍然可用。再次加载之前，失败导入会从临时
模块命名空间中清除。

## 插件上下文与共享服务

每个插件都有自己的 `PluginContext`。上下文记录该插件创建的服务和事件订阅，因此清理时只会
移除该插件自己的注册项。插件的停止钩子负责释放客户端、任务等资源，初始化只完成了一部分
时也要能够释放。

插件在 `capabilities` 中列出共享服务，并在初始化时注册。消费者通过 `context.get_service(...)` 或
`context.try_get_service(...)` 按名称获取服务，再用自己定义的可运行时检查 Python `Protocol` 校验。
声明的服务没有注册，或插件注册了未声明的服务时，启动会失败。消费者必须先在 `dependencies` 中声明
提供者，否则获取服务时会报 `UndeclaredDependencyError`，初始化失败。

## 配置

每个插件可以提供一个 `PluginSettings` 子类。管理器读取带 `RELIAFORGE_<PLUGIN_ID>_` 前缀的
变量，创建一个经过校验的实例，并放入插件上下文。同一个类还会生成公开配置 Schema。API 响应
和启停错误不会包含密钥值。

## 状态、健康和操作

运行状态记录插件是已发现、已验证、已初始化、运行中、已停止还是出错。健康状态单独记录健康、
降级、错误或停止。

`/live`、`/ready` 和 `/status` 返回内存状态，不会联系外部系统，也不会执行修复。初始化、
启动、停止和每个事件处理器都有时间限制。

每个插件响应都包含 `available_actions`。管理器根据当前实例、状态、依赖、运行中的依赖方以及
调用方解析后的角色计算该列表。非 `admin` 调用方会收到空的 `available_actions` 列表，且 API
会认证并重新检查每项操作请求。

## 认证与 RBAC

ReliaForge 强制执行三层有序管理角色：`viewer` < `operator` < `admin`。

- 在 `development` 模式（仅限本地回环的开发与测试）下，管理请求固定解析为 `role="admin"`，
  `groups` 为空列表。
- 在 `proxy` 模式下，后端先校验直连对端地址是否在 `RELIAFORGE_PROXY_TRUSTED_NETWORKS` 中，
  并校验身份头（`RELIAFORGE_PROXY_IDENTITY_HEADER`，默认 `X-ReliaForge-Identity`）与共享密钥
  （`RELIAFORGE_PROXY_SECRET_HEADER`，默认 `X-ReliaForge-Proxy-Secret`），再从
  `RELIAFORGE_PROXY_GROUPS_HEADER`（默认 `X-ReliaForge-Groups`）解析用户组。
- `X-ReliaForge-Groups` 支持逗号分隔字符串（`ops, sre`）或 JSON 字符串数组
  （`["ops", "sre"]`）。非字符串项、无效 JSON 数组和重复项会被安全忽略。
- `RELIAFORGE_RBAC_OPERATOR_GROUPS` 与 `RELIAFORGE_RBAC_ADMIN_GROUPS` 将组名映射到角色。当两者
  都为空时，已认证的代理调用方仍默认为 `admin` 以保持向后兼容；配置了其中任一项后，命中
  `admin` 组优先于 `operator` 组，未命中任何配置组的调用方解析为 `viewer`。
- `GET /api/v1/me` 需要管理认证，返回 `identity`、`source`、`role` 和 `groups`。
- `POST /api/v1/plugins/{plugin_id}/start`、`/stop` 和 `/restart` 通过
  `require_minimum_role("admin")` 限制仅 `admin` 可调用。插件路由也可在 HTTP 或 WebSocket 接口上
  使用 `require_minimum_role(...)`（权限不足时返回 HTTP `403` 或 WebSocket `1008`）。
- 公开插件目录读取（`GET /api/v1/plugins`、`GET /api/v1/plugins/{plugin_id}`）会尝试非阻断
  认证：未认证请求按 `viewer` 计算，返回 `available_actions: []`。

## 前端 UI 模式与 Schema 运维手册引擎

`manifest.json` 通过 `frontend.ui_mode` 声明控制台如何呈现插件：

- `"none"`（默认）：纯后端插件，无控制台 UI 资源或运维手册 Schema。
- `"esm"`：在管理认证保护下通过 `GET /api/v1/plugins/{plugin_id}/ui/{asset_path}` 提供
  `<plugin_dir>/ui/dist` 中的静态资源，并在 `FrontendView` 中暴露带内容摘要哈希的
  `entry_url` 和 `style_url`。
- `"schema"`：零前端模式，由 `reliaforge.runbooks` 暴露操作 Schema 与执行路由，供宿主控制台
  自动渲染表单与日志流。

`create_runbook_router(plugin, registry)` 为每个路由实例维护隔离的进程内状态（待确认令牌、
有界运行历史和单次运行的有界日志缓冲），且在插件非 `running` 状态时返回 HTTP `503`：

- `GET /spec`：返回插件与注册表标题、已声明操作（含 `risk`、`minimum_role`、`confirm` 及
  脱敏后的 `parameters_schema`，会移除 `SecretStr` 字段的 `default`）以及 `recent_runs`。
- `POST /actions/{action_id}/preview`：校验 `action.minimum_role`，使用操作的 Pydantic v2
  模型校验参数，调用可选的 `preview_builder`，签发绑定 `actor` 与 `action_id` 的短期一次性
  `token`，并返回 `target`、`risk`、`summary`、`warnings` 和 `expires_at`。
- `POST /actions/{action_id}/execute`：再次校验 `action.minimum_role`，消费一次性令牌（重放、
  过期或操作不匹配返回 `400`，他人令牌返回 `403`），在 `action_timeout_seconds` 超时限制内
  运行异步处理器，并返回 `run_id`、`audit_id`、`status`、`summary`、`logs` 与 JSON `result`。
  未捕获异常和超时会安全映射为 `status: "failed"`，仅暴露异常类型名。
- `GET /runs/{run_id}` 与 `GET /runs/{run_id}/stream`：查看已记录的运行详情，或以
  `text/event-stream` SSE 形式流式推送 `ctx.log(...)` 日志事件、`: ping` 保活注释和结束时的
  `done` 事件。
- 可选审计集成：每次运行结束后，引擎会通过 `context.try_get_service` 依次查找
  `"ops_audit.recorder"` 和 `"ops.audit"`（`RunbookAuditRecorder`）。未声明依赖、服务不兼容或
  审计写入失败都会被安全隔离，不会影响运维手册执行本身。

## 事件与关闭

事件总线并发调用当前订阅者。处理器出错或超时时，结果会写入投递报告，但不会影响其他处理器。
事件只保存在内存中，不是持久队列。

插件停止时，即使停止钩子失败，管理器也会移除它的服务和订阅。启停超时包括等待管理器锁的时间。
进程关闭时，ReliaForge 不会绕过该锁，也不会修改正在执行的插件操作。

插件会作为受信任代码在后端进程内运行。安全沙箱不会把它们与进程或其他插件隔离。
