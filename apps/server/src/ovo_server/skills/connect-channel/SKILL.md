---
name: connect-channel
description: Connect Telegram, Discord, Slack, WeCom, or WeChat to OpenOctopus. Use when the user wants to add, fix, or manage an IM channel integration.
---

# Connect a Channel

Guide the user through connecting and managing one IM channel (Telegram,
Discord, Slack, WeCom, WeChat). Built-in skills are read-only — never try to
edit them.

## Red line — secrets never enter chat

NEVER ask the user to paste Bot Tokens, Signing Secrets, or AES keys into the
conversation. Chat is logged and replayed into model context; secrets stay out.

- Org group bots (Discord / Telegram / Slack / WeCom) are configured with
  `ovo_configure_channel`: it raises a HITL approval card whose password inputs
  collect the credentials in memory and encrypt them at rest. Never put secrets
  in tool arguments.
- For any other secret entry, call `ovo_prepare_secret_form` to hand the user a
  dynamic deep link, and never accept the value in chat.
- Credentials are AES-256-GCM encrypted at rest; the UI only shows a masked
  tail, so "is it set?" can be checked without exposing the value.

## Steps

0. Unlock channel tools: call `ovo_load_tool_group(group="channels")`
   (unlocks `ovo_configure_channel`, `ovo_manage_channel`, and
   `ovo_prepare_secret_form`).
1. Inspect current state (read-only): `ovo_list_self_config(kind="channels")`
   returns channels across the user's personal space AND all joined orgs,
   including `id`, `team_id`, `org_name`, `kind`, `name`, `group_policy`,
   `enabled`, and `credentials_set` — never secrets.
2. Ask which platform the user wants. Kinds: `telegram`, `discord`, `slack`,
   `wecom`, `wechat`. Suggest a recognisable connection name.
3. **Org group bots** (`discord`, `telegram`, `slack`, `wecom`):
   - Call `ovo_configure_channel(kind=..., name=..., scope="org", org=...,
     group_policy="mention"|"all"|"ai_decides")`. The target org is matched by
     UUID, slug, or case-insensitive name and requires org admin/owner role.
   - The HITL approval card asks for the platform credentials:
     - **discord** — `bot_token` (required), `public_key` (optional)
     - **telegram** — `bot_token` (required), `secret_token` (optional)
     - **slack** — `bot_token` (required), `signing_secret` (required)
     - **wecom** — `corp_id`, `agent_id`, `secret`, `token`,
       `encoding_aes_key`
   - On approval the connection is created, credentials are encrypted, and a
     `webhook_url` plus a dynamic `ui_url`
     (`{base}/#/organizations?org=<id>&tab=channels&kind=<kind>`) are returned.
     Telegram/Discord slash commands are registered best-effort.
4. **Personal WeChat** (`wechat`): WeChat iLink uses QR pairing rather than
   static tokens. Calling `ovo_configure_channel(kind="wechat", ...)` returns
   the Personal Settings QR-scan link
   (`{base}/#/settings?section=channels`) — direct the user there and have
   them scan the QR code.
5. **Manage existing channels**: call `ovo_manage_channel(channel=..., action=...)`
   where `channel` is a connection UUID or name across the user's
   admin-accessible teams, and `action` is `enable`, `disable`, or `delete`.
6. **Deep links via `ovo_prepare_secret_form`**:
   `ovo_prepare_secret_form(target, fields=None, scope="", org="")` resolves
   `org` (UUID, slug, or case-insensitive name) and builds a real deep link from
   the public base URL:
   - org group channels (`discord`/`telegram`/`slack`/`wecom`, or `scope="org"`
     with `channel`/`channels`) →
     `{base}/#/organizations?org=<id>&tab=channels&kind=<kind>` (`org=` omitted
     if no org was specified/matched; `kind=` omitted if generic)
   - personal channels / WeChat (`wechat`, or personal `channel`/`channels`) →
     `{base}/#/settings?section=channels`
   - org models (`scope="org"` with `model`/`provider`) →
     `{base}/#/organizations?org=<id>&tab=models`; personal models →
     `{base}/#/settings?section=models`
   - org MCP (`target="org_mcp"` or `scope="org"` with `mcp`) →
     `{base}/#/organizations?org=<id>&tab=mcp`; personal MCP →
     `{base}/#/mcp`
7. If the user pastes a secret into chat anyway, do not echo it back; point them
   at the secure form or HITL card and avoid repeating the value.
8. After the connection is created and enabled, verify with a test send:
   `message(channel="<kind or name>", content="...")`. The tool resolves enabled
   connections by UUID, exact name, or kind; with no prior chat binding it needs
   an explicit `chat_id`.

## Notes

- Outbound proactive messages are synced into the channel's conversation
  history, so follow-ups keep context.
- Inbound webhooks are verified statelessly per replica; no extra server setup.
- Group behaviour follows the connection's `group_policy`; check it in the
  channel list before troubleshooting "the bot ignores the group".
