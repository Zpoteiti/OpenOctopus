---
name: manage-cron
description: Create, list, update, or disable scheduled cron jobs via the cron tool. Use when the user wants recurring tasks or reminders on a schedule.
---

# Manage Cron Jobs

Use the `cron` tool for scheduled work. Actions: `list`, `create`, `update`,
`delete`. Job kinds: `cron`, `heartbeat`, `dream` (default `cron`).
Schedules are standard **5-field UTC cron** expressions (e.g. `0 9 * * *`).
Confirm the schedule and timezone with the user before creating — these strings
are always interpreted as UTC.

## Timezone & local-time conversion

Check the `<message-time>` note attached to the user's message. It tells you the
user's configured IANA timezone and their current local time, e.g.
`<message-time>2026-12-23 09:21 Wed · Asia/Shanghai (UTC+08:00)</message-time>`.

Convert the user's requested local time into UTC before writing the cron
expression. Example: `"10 am Monday"` in `Asia/Shanghai (UTC+08:00)` is
08:00 UTC earlier that day, so the cron expression is `0 2 * * 1`.

If `<message-time>` says the user's timezone is **not configured**, ask the user
for their timezone (IANA name or offset like `UTC+8`), save it with
`ovo_set_user_timezone(timezone="...")`, and only then create any local-time
schedule.

## Create

`cron(action="create", name=..., cron_expression=..., prompt=..., kind="cron")`

- `name` — human-readable label (defaults to "<kind> job" when empty).
- `prompt` — the instruction the agent runs on each trigger. Write it so the run
  is **silent by default**: send `message(channel=..., content=...)` only when
  something genuinely needs attention; otherwise call
  `message(channel='NO_ACTION', content='everything normal, nothing to report')`
  (records an audit row, sends nothing to the user).
- `enabled` — defaults to `True`.

## List / inspect

- `cron(action="list")` returns id, name, kind, cron_expression, enabled, and
  scheduled_at for the org.
- Read-only alternative: `ovo_list_self_config(kind="automations")`.

## Update / disable

`cron(action="update", job_id="<uuid>", ...)` — optional fields are applied when
provided: `name`, `cron_expression`, `prompt`.

`enabled` is always written on update (the parameter defaults to `True`), so
**to disable a job pass `enabled=False`**; `enabled=True` re-enables it. `job_id`
must be the UUID returned by list/create. `cron(action="delete", job_id=...)`
removes the job permanently.

## Silent-by-default rule

Cron and heartbeat runs are prefixed by the runtime with an autonomous-run
instruction. Always bake the NO_ACTION contract into the job's `prompt` so quiet
runs never ping the user:

```text
Check X. If something needs attention, notify via message(channel="<kind or
name>", content="..."). If everything is normal, call
message(channel='NO_ACTION', content='everything normal, nothing to report').
```

- `message` resolves channels by UUID, exact name, or kind; with no prior chat
  binding it requires an explicit `chat_id`.
- After creating, report the name, cron expression, and the computed next
  scheduled time (UTC) back to the user.
