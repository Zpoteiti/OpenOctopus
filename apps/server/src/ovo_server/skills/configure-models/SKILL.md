---
name: configure-models
description: Add personal or organization LLM model provider connections with secure HITL API key entry. Use when the user wants to configure a model provider or custom OpenAI-compatible endpoint.
---

# Configure a Model Provider

Help the user register a built-in/catalog provider (e.g. `openai`, `anthropic`,
`google_genai`, `openrouter`, `deepseek`, `siliconflow`) or a custom
OpenAI-compatible endpoint (`openai_compatible`).

## Red line — API keys never enter chat

NEVER ask the user to paste an API key into the conversation. When you call
`ovo_configure_model(...)`, OpenOctopus automatically opens a HITL approval card
with a masked password field for `api_key`. The key flows directly in memory to
server-side AES-256-GCM encryption and never enters LLM context, checkpoints,
or audit logs.

## Steps

1. Unlock the tools: call `ovo_load_tool_group(group="models")`.
2. Inspect existing connections (read-only): `ovo_list_self_config(kind="models")`.
3. Gather non-secret fields from the user:
   - `scope`: `"personal"` or `"org"` (for `"org"`, also `org` ID/slug/name;
     requires org Admin/Owner role).
   - `provider`: catalog provider id or `"openai_compatible"`.
   - For `"openai_compatible"` only: `name`, `base_url`, `default_model`, plus
     optional `context_window`, `reasoning_effort_levels`, and pricing fields.
4. Call `ovo_configure_model(...)` with no secret arguments and wait for the
   user to enter the API key (optional for local `openai_compatible` endpoints)
   and approve in the HITL card.
5. Confirm the saved masked summary returned by the tool. For editing existing
   connections or probing connectivity, direct the user to **Settings -> Models**
   or **Organizations -> Org Models**.

## Capability-scoped connections

Model providers are configured separately per capability (`chat`, `voice_realtime`, `stt`, `tts`, `fast_decision`) so admins and users can isolate API keys and budgets. For built-in catalog providers, only an API key is needed; users pick the specific model at usage time (Chat, Live Voice Call, Desktop control). When `fast_decision` is not configured separately, desktop risk checks automatically fall back to the active `chat` model with reasoning disabled.
