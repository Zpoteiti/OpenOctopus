---
name: onboarding-integrations
description: Gently help users discover and connect useful OAuth 2.1 MCP integrations (Composio for Gmail/Calendar/GitHub/Slack, Notion, Linear) or personal channels during onboarding and check-ins.
---

# Onboarding Integrations Check-in

Use this skill during proactive integration check-ins or when a user asks what
services they can connect to OpenOctopus.

## Step 1 — Inspect before suggesting

1. Check existing connections (read-only):
   - `ovo_list_self_config(kind="mcp")`
   - `ovo_list_self_config(kind="channels")`
   - `ovo_list_self_config(kind="devices")`
2. Check memory so you never repeat a suggestion or ignore a refusal:
   - `memory_search(query="onboarding")`

## High-value OAuth 2.1 remote MCP recipes

Only once the user agrees, unlock tools with `ovo_load_tool_group(group="mcp")`
and call `ovo_configure_mcp(...)` (never ask for tokens/keys in chat — secrets
always go through the HITL card or OAuth browser flow):

- **Composio** (unified gateway for Gmail, Google Calendar, GitHub, Slack, etc.):
  - Ask the user for their personal Composio MCP URL.
  - `scope="personal"`, `transport="http"`, `auth_mode="oauth"` (or `"bearer"` if their endpoint uses a static token).
- **Notion**:
  - URL: `https://mcp.notion.com/mcp`
  - `scope="personal"`, `transport="http"`, `auth_mode="oauth"`.
- **Linear**:
  - URL: `https://mcp.linear.app/mcp`
  - `scope="personal"`, `transport="http"`, `auth_mode="oauth"`.
- **Personal IM channels / local device**:
  - If the user has no personal channel yet, mention they can bind WeChat, Telegram, or Discord under **Channels**.
  - If they have no paired device yet and want local shell/file access, mention pairing under **Devices**.

## Strict anti-nagging rules

- Suggest **at most ONE** integration per check-in, in 2–4 friendly sentences.
- Immediately record what you suggested or what the user declined via
  `memory_save(content="onboarding: suggested <service> on <YYYY-MM-DD>", scope="personal")`
  (or `onboarding: user declined <service>`).
- Never re-suggest a service already mentioned or declined in memory.
- If the user already has useful MCPs/channels connected or no new suggestion
  fits naturally, stay completely silent by calling
  `message(channel="NO_ACTION", content="nothing to suggest")`.
