# Changelog

All notable changes to ReliaForge Backend are documented here.

## 0.2.1 - 2026-12-13

- Update the development dependency `filelock` to 4.3.0 for `pip-audit`.
- Check the liveness, readiness and status versions against the package version. The API response formats are unchanged.

## 0.2.0 - 2026-11-29

- Add header-driven 3-tier proxy RBAC (`viewer` / `operator` / `admin` via `RELIAFORGE_PROXY_GROUPS_HEADER`, `RELIAFORGE_RBAC_OPERATOR_GROUPS`, and `RELIAFORGE_RBAC_ADMIN_GROUPS`), authenticated `GET /api/v1/me`, `require_minimum_role`, admin-gated `/start|/stop|/restart` lifecycle routes, and role-filtered `available_actions`.
- Add the zero-frontend schema-driven Python runbook engine (`reliaforge.runbooks`, `ui_mode: "schema"`), featuring single-use preview/execute confirmation tokens, SSE run log streaming (`/runs/{run_id}/stream`), and optional `ops_audit.recorder` / `ops.audit` integration.
- Upgrade the bundled `runbook` plugin to `ui_mode: "schema"` with three typed operational actions (`service.health_check`, `cache.purge_namespace`, `traffic.drain_region`), and add the `reliaforge-scaffold --ui-mode schema` template.
- Add `frontend.ui_mode` (`"none" | "esm" | "schema"`), `frontend.nav`, `frontend.provides_themes`, optional dependencies, plugin UI asset serving (`/api/v1/plugins/{plugin_id}/ui/{asset_path}`), and `RELIAFORGE_CONSOLE_DIR` console hosting.
- Clarify the platform's role (plugins provide developer-owned Python services; runbooks are one example), require consumers to declare providers in manifest dependencies, run cleanup after partial initialization fails, times out, or is cancelled, and add the bilingual plugin development tutorial.

## 0.1.0 - 2026-08-28

- Publish the manifest-first plugin runtime, lifecycle manager, and management API.
- Add typed settings, capability contracts, dependency isolation, and bounded event delivery.
- Add neutral demo and runbook plugins plus a tested plugin scaffold.
- Add strict type, coverage, package, dependency, hygiene, and real-process release gates.
