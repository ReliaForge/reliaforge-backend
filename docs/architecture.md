# Architecture

[简体中文](zh/architecture.md)

The FastAPI application exposes the management API and plugin-owned routes. One plugin manager
loads plugins and controls their state.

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

## Discovery and dependency checks

The manager reads all `manifest.json` files from configured directories and installed
`reliaforge.plugins` entry points before importing Python code. It applies any `enabled_plugins`
or `disabled_plugins` filters, then checks duplicate IDs, API versions, missing or incompatible
dependencies, cycles, and duplicate capability names. Optional dependencies (`"optional": true`)
are skipped when absent, enforce version checks and startup ordering when present, and do not
block consumers or provider stop operations. Any validation error stops backend startup. After the
complete graph passes, plugins are imported in dependency order.

An import or constructor failure becomes a `load_error` record without the original exception text.
Plugins that depend on it become `dependency_unavailable`. Unrelated plugins and the management API
remain available. A failed import is removed from its temporary module namespace before another load.

## Plugin context and shared services

Each plugin receives its own `PluginContext`. The context records which services and event
subscriptions the plugin created, so cleanup removes only that plugin's registrations. The plugin's
stop hook releases its own clients, tasks, and other resources, including after partial initialization.

A plugin lists each shared service in `capabilities`, then registers it during initialization.
Consumers request the service by name and validate it against their own runtime-checkable Python
`Protocol` via `context.get_service(...)` or `context.try_get_service(...)`. Startup fails when a
declared service is missing or a plugin registers an undeclared service. A consumer must declare
the provider in `dependencies` before resolving its service; otherwise initialization fails with
`UndeclaredDependencyError`.

## Settings

Each plugin can provide one `PluginSettings` subclass. The manager reads variables with the
`RELIAFORGE_<PLUGIN_ID>_` prefix, creates one validated instance, and places it in the plugin
context. The same class generates the public configuration schema. Secret values are not included
in API responses or lifecycle errors.

## State, health, and actions

Lifecycle state records whether a plugin is discovered, validated, initialized, running, stopped,
or in error. Health separately records healthy, degraded, error, or stopped.

`/live`, `/ready`, and `/status` return in-memory state. They do not contact external systems or
repair anything. Initialization, startup, shutdown, and each event handler have time limits.

Each plugin response includes `available_actions`. The manager calculates it from the current
instance, state, dependencies, running dependents, and the caller's resolved role. Non-`admin`
callers receive an empty `available_actions` list, and the API authenticates and rechecks every
requested action.

## Authentication and RBAC

ReliaForge enforces three ordered management roles: `viewer` < `operator` < `admin`.

- In `development` mode (loopback-only local development and test), management requests resolve to
  `role="admin"` with empty `groups`.
- In `proxy` mode, the backend validates the direct socket peer against
  `RELIAFORGE_PROXY_TRUSTED_NETWORKS`, the identity header (`RELIAFORGE_PROXY_IDENTITY_HEADER`,
  default `X-ReliaForge-Identity`), and the shared secret (`RELIAFORGE_PROXY_SECRET_HEADER`,
  default `X-ReliaForge-Proxy-Secret`), then parses groups from `RELIAFORGE_PROXY_GROUPS_HEADER`
  (default `X-ReliaForge-Groups`).
- `X-ReliaForge-Groups` accepts a comma-separated list (`ops, sre`) or a JSON string array
  (`["ops", "sre"]`). Non-string items, invalid JSON arrays, and duplicates are ignored safely.
- `RELIAFORGE_RBAC_OPERATOR_GROUPS` and `RELIAFORGE_RBAC_ADMIN_GROUPS` map group names to roles. If
  both settings are empty, authenticated proxy callers retain `admin` access for backward
  compatibility. Once either setting is non-empty, matching `admin` groups take precedence over
  `operator` groups, and unmatched callers resolve to `viewer`.
- `GET /api/v1/me` requires management auth and returns `identity`, `source`, `role`, and `groups`.
- `POST /api/v1/plugins/{plugin_id}/start`, `/stop`, and `/restart` require `admin` via
  `require_minimum_role("admin")`. Plugin routes can apply `require_minimum_role(...)` on HTTP or
  WebSocket endpoints (failing with HTTP `403` or WebSocket `1008`).
- Public catalog reads (`GET /api/v1/plugins`, `GET /api/v1/plugins/{plugin_id}`) attempt
  non-failing authentication: unauthenticated requests evaluate as `viewer`, returning
  `available_actions: []`.

## Frontend UI modes and schema runbook engine

`manifest.json` declares how the console renders a plugin via `frontend.ui_mode`:

- `"none"` (default): backend-only plugin with no console UI bundle or runbook schema.
- `"esm"`: serves static assets under `<plugin_dir>/ui/dist` behind management auth at
  `GET /api/v1/plugins/{plugin_id}/ui/{asset_path}`, exposing content-hashed `entry_url` and
  `style_url` on `FrontendView`.
- `"schema"`: zero-frontend mode where `reliaforge.runbooks` exposes action schemas and execution
  routes for the host console to render automatically.

`create_runbook_router(plugin, registry)` isolates per-router state (pending confirmation tokens,
bounded run history, and bounded per-run log buffers) and fails with HTTP `503` whenever the plugin
is not `running`:

- `GET /spec`: returns plugin/registry titles, declared actions (each with `risk`, `minimum_role`,
  `confirm`, and sanitized `parameters_schema` stripping `default` from `SecretStr` fields), and
  `recent_runs`.
- `POST /actions/{action_id}/preview`: enforces `action.minimum_role`, validates parameters with the
  action's Pydantic v2 model, runs any `preview_builder`, and issues a short-lived, single-use
  `token` bound to both `actor` and `action_id` along with `target`, `risk`, `summary`, `warnings`,
  and `expires_at`.
- `POST /actions/{action_id}/execute`: re-checks `action.minimum_role`, consumes the single-use
  token (rejecting replayed, expired, or action-mismatched tokens with `400` and another
  operator's token with `403`), runs the async handler within `action_timeout_seconds`, and returns
  `run_id`, `audit_id`, `status`, `summary`, `logs`, and JSON `result`. Unhandled exceptions and
  timeouts map safely to `status: "failed"` using only the exception type name.
- `GET /runs/{run_id}` and `GET /runs/{run_id}/stream`: inspect stored runs or stream live
  `ctx.log(...)` entries as `text/event-stream` SSE `log` events, periodic `: ping` keepalives, and
  a terminal `done` event.
- Optional audit recording: after each run finishes, the engine checks `context.try_get_service`
  for `"ops_audit.recorder"` and then `"ops.audit"` (`RunbookAuditRecorder`). Missing provider
  declarations, incompatible services, or recorder errors never fail runbook execution.

## Events and shutdown

The event bus calls current subscribers concurrently. A handler error or timeout appears in the
delivery report without failing other handlers. Events stay in memory and are not a durable queue.

When a plugin stops, the manager removes its services and subscriptions even if the stop hook fails.
Lifecycle timeouts include time waiting for the manager lock. During process shutdown, ReliaForge
does not bypass that lock or mutate a plugin operation already in progress.

Plugins run as trusted code inside the backend process. They are not isolated from the process or
from one another by a security sandbox.
