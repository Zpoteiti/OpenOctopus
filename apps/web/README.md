# apps/web — React + TypeScript + Vite SPA (Phase 3)

Placeholder for the Phase 3 web client. It will 100% share its UI codebase with
`apps/desktop` (Electron reuses the same React app).

Planned contents:

- Chat UI with SSE streaming (token deltas, tool status, HITL approval cards)
- Artifacts side preview panel
- Approval / plugin center, Admin control plane
- Real-time sync via NATS-backed SSE (zero polling)

Build tooling (Vite + TypeScript + shared design system) lands in Phase 3.