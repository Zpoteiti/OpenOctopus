# evals/ — deepagents-evals benchmark suites (placeholder)

Placeholder for the evaluation harness (baseline lands in Phase 1).

Planned contents:

- `deepagents-evals` suites exercising the DeepAgents + LangGraph runtime
  (tool use, `write_todos` planning, subagents, HITL `interrupt_on` flows)
- Regression scripts run against the Langfuse trace/eval API
  (self-hosted Langfuse v3 at `127.0.0.1:3005` — the single observability channel)
- Multi-replica correctness checks (state continuity across server replicas)