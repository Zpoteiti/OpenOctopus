---
name: connect-channel
description: Connect Telegram, Discord, Slack, WeCom, or WeChat to OpenOctopus. Use when the user wants to add, fix, or verify an IM channel integration.
---

# Connect a Channel

Guide the user through connecting one IM channel (Telegram, Discord, Slack,
WeCom, WeChat). Built-in skills are read-only — never try to edit them.

## Red line — secrets never enter chat

NEVER ask the user to paste Bot Tokens, Signing Secrets, or AES keys into the
conversation. Chat is logged and replayed into model context; secrets stay out.

- Always call `ovo_prepare_secret_form` (e.g. `target="telegram"`) to hand the
  user the secure form URL, or simply direct them to **Settings -> Channels**.
- Credentials are AES-256-GCM encrypted at rest; the UI only shows a masked
  tail, so "is it set?" can be checked without exposing the value.

## Steps

0. Unlock channel tools: call `ovo_load_tool_group(group="channels")`.
1. Inspect current state (read-only): `ovo_list_self_config(kind="channels")`
   returns id, kind, name, group_policy, enabled — never secrets.
2. Ask which platform the user wants. Kinds: `telegram`, `discord`, `slack`,
   `wecom`, `wechat`. Suggest a recognisable connection name.
3. Call `ovo_prepare_secret_form` with the kind as `target`; tell the user to
   open the returned `settings_url` and fill in the fields for that platform:
   - **telegram** — `bot_token` (from @BotFather); optional `secret_token` for
     webhook verification.
   - **discord** — `bot_token`; `public_key` (Ed25519) for signature checks.
   - **slack** — `bot_token` + `signing_secret` (+ `bot_id` for mentions).
   - **wecom** — `callback_token` + `encoding_aeskey` (callback encryption) and
     a group-robot `webhook_url` for outbound delivery.
   - **wechat** — iLink bridge `secret` and `gateway_url`.
4. If the user pastes a secret into chat anyway, do not echo it back; point them
   at the secure form and avoid repeating the value.
5. After the connection is created and enabled, verify with a test send:
   `message(channel="<kind or name>", content="...")`. The tool resolves enabled
   connections by UUID, exact name, or kind; with no prior chat binding it needs
   an explicit `chat_id`.

## Notes

- Outbound proactive messages are synced into the channel's conversation
  history, so follow-ups keep context.
- Inbound webhooks are verified statelessly per replica; no extra server setup.
- Group behaviour follows the connection's `group_policy`; check it in the
  channel list before troubleshooting "the bot ignores the group".
