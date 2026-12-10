# Package upgrade validation

Date: 2026-10-12. Branch: `codex/mcp-connections`, based on tray client `c13d9fd`.

Python dependencies are resolved in `server/uv.lock` and `client/uv.lock`; CI,
the Server image and frozen Client consume those locks. The local validation
used independent Python 3.12 virtual environments, leaving Conda unchanged.
The frontend continues to use its npm lock.

The main upgrades are Harness 0.55.0, Pydantic AI 2.55.0, Pydantic 2.14.1,
FastMCP 4.1.0, MCP SDK 2.3.0, SQLAlchemy 2.1.4, FastAPI 0.143.0,
Anthropic 1.13.0, MarkItDown 0.1.8, React 19.3.0 and Vite 8.3.4.

TypeScript remains 5.9.3 because the OpenAPI generator and lint tooling do not
support the latest major together. DingTalk retains 0.24.4b1 for the stream
cancellation fix documented in the channel spec. Intel macOS retains its
cryptography <49 wheel constraint; other targets use >=50.0.2. DBOS 3.2.0
and HTTPX2 2.13.1 already matched the latest published stable releases checked.

## Verified locally

- Server Ruff and Mypy; Client Ruff and strict Mypy.
- Client: 721 passed, 30 skipped, 10 subtests.
- Frontend: lint, type check/build, unchanged generated OpenAPI types,
  181 unit/component tests and two Chromium browser end-to-end tests.
- Server full regression: 2402 passed, six skipped, one failure caused by a
  remote fixture changing while the run was already in progress. The final
  affected MCP end-to-end file was rerun: all three tests passed. It covers
  private conversation sessions, negotiated modern HTTP calls, legacy HTTP
  calls and idle expiry. The original full run is not recorded as all-green.
- Harness/provider/MCP focused regression: 57 passed, including process-kill
  recovery around model, memory and foreground/background agent execution.
- Linux frozen Client build, document corpus smoke and runtime smoke passed:
  document conversion child, exec, bounded stdio MCP, GUI/Core pipe and
  tray single-instance behavior. These use `/tmp` output directories.
- Locked Server Docker image built and ran as `openoctopus`, with PostgreSQL
  and object storage health checks and packaged HTML returning HTTP 200.

Isolated PostgreSQL and object storage containers were used. No existing
development database was reset. Upstream DBOS durability still wraps only
`mcp` and `dynamic` toolsets, so the existing `DurableTools` wrapper remains.

## Remaining external acceptance

The updated Windows/macOS CI matrix has not run. Interactive tray visibility,
credential prompts, browser handoff and autostart require actual desktops.
No live Notion/GitHub account or enterprise provider acceptance was performed.
The capacity opt-in harnesses were not enabled in this local regression.
PR #26 remains unmerged. Stage B is recorded separately in
[MCP connection validation](2026-10-12-mcp-connections-validation.md).
