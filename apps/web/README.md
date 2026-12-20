# apps/web — React 19 + TypeScript + Vite + Tailwind web client (Phase 3 P3-PR1)

The **single** React UI codebase — `apps/desktop` (Electron) reuses 100% of this
build output; there is never a second copy of the UI.

## Stack

- React 19 + TypeScript (strict) + Vite 6 + Tailwind CSS 4 (class-based dark mode).
- Brand: the unified octopus mark (`assets/ovo-mark.png`, teal identity continued
  from v1), bilingual zh/en i18n, persisted theme + locale.
- Routing: **HashRouter** — the same build runs under static hosting (ovo-server)
  and inside the Electron shell loaded from `file://`.

## Feature map

| Area | Implementation |
|---|---|
| Team Switcher (top-left) | Personal Space / team switching, team creation, invite-code redemption (`state/teams.tsx`, `components/TeamSwitcher.tsx`). |
| Chat | Zero-polling NATS-backed SSE (`lib/sse.ts` fetch-stream client with bearer auth + backoff reconnect): streaming tokens, run lifecycle, native HITL approval / multi-select question cards (`components/ApprovalCard.tsx`), online-device indicator (`components/DeviceStatus.tsx`). |
| Scroll stability | v1 lessons applied: synchronous wheel-up intent capture, pinned auto-scroll only while pinned, full `React.memo` bubbles with stable keys (`components/ChatView.tsx`). |
| Artifacts | Side preview panel: Markdown / sandboxed iframe HTML / Mermaid / SVG / syntax-highlighted code + one-click download (`components/ArtifactPanel.tsx`, `lib/artifacts.ts`). |
| Admin pages | Devices (pairing codes + hard capability switches + grants), Workspace (cloud + device file browsing), three-tier MCP, Automations/Dream/Webhooks, Memory (SOUL.md/MEMORY.md + semantic search), Observability (Langfuse link — the single tracing channel), Settings (3-tier model config, members, invites, PATs, channels). |

## Server integration

`ovo-server` optionally static-hosts `apps/web/dist` (`OVO_WEB_DIST_DIR`, else
auto-detect repo layout, else `/app/web-dist` in Docker). The Docker `app` image
multi-stage builds this app and serves it at `http://127.0.0.1:8090`.

## Gates

```bash
npm ci
npm run lint        # eslint
npm run typecheck   # tsc --noEmit
npm run test        # vitest (team switch, SSE stream, HITL, artifacts, scroll)
npm run build       # vite build -> dist/
```

All of the above run in CI via the `web-ci` job of `.github/workflows/ci-v2.yml`.