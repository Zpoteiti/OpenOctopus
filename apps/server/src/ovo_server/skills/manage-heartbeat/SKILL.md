---
name: manage-heartbeat
description: Set up periodic heartbeat automations that inspect authorized MCP sources and memory and report only actionable findings. Use for ongoing monitoring requests.
---

# Manage Heartbeat Automations

A heartbeat is a periodic job (`kind="heartbeat"`) created with the `cron` tool.
On each trigger it runs an agent turn that inspects the user's authorized MCP
sources and memory, and reports **only when something is actionable**.

## Silent by default

The runtime prefixes every heartbeat prompt with an autonomous-run instruction.
Honour this contract in the job prompt:

- Actionable finding → notify: `message(channel="<kind/name/uuid>", content=...)`.
- Everything normal → `message(channel='NO_ACTION', content='everything normal,
  nothing to report')` — sends nothing, writes an audit row.

Never send chatty "all good" pings on a schedule; silence is the default outcome.

## Create a heartbeat

1. Clarify with the user: what to inspect (which MCP sources / memory topics),
   how often (5-field UTC cron, e.g. `0 */6 * * *`), what counts as actionable,
   and where alerts should go (channel kind, name, or UUID).
2. Create: `cron(action="create", name="...", cron_expression="...",
   kind="heartbeat", prompt=...)`.
3. Write the prompt as a checklist: inspect the authorized sources, compare
   against memory / expectations, then branch to the NO_ACTION contract above.
4. Confirm the schedule back to the user (times are UTC).

## Manage existing heartbeats

- List: `cron(action="list")` or `ovo_list_self_config(kind="automations")`.
- Reschedule / retarget: `cron(action="update", job_id=..., cron_expression=...,
  prompt=...)`.
- Pause: `cron(action="update", job_id=..., enabled=False)` — note that update
  always writes `enabled`, so pass the value you want.
- Remove: `cron(action="delete", job_id=...)`.

## Scope notes

- Heartbeats see only what the run's speaker is authorized to see: personal MCP
  servers are speaker-isolated, org servers are shared; memory access follows
  the same permissions. Do not promise visibility into sources the user cannot
  authorize.
- Keep each heartbeat narrow — one concern per job is easier to keep quiet and
  easier to tune than a mega-check.
