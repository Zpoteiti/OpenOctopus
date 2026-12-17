# OpenOctopus demo playbook (3 × 30 seconds)

Record these three clips in order. Each one is self-contained, uses real UI,
and ends on a visible result. Export a 12–15 s GIF (≤ 10 MB) plus a 1080p MP4
per script, then embed the GIFs in the README hero area.

## Before you record

- **Resolution**: 1920×1080, 16:9, 60 fps; browser zoom 110–125 % so text is
  legible after GIF downscaling. For the phone shots use a 9:16 picture-in-picture
  inset (390×844) in the lower-right corner.
- **Account**: a clean administrator account with:
  - one paired Linux devbox online (name it `home-box`),
  - one Discord or WeCom shared group where `@OvO` is present,
  - the default LLM Provider configured.
- **Data**: pre-create `~/demo/nginx-error.log` with 200 believable lines, and a
  Discord channel `#ops`. Keep secrets and personal emails off-screen.
- **Clean state**: close unrelated tabs, hide OS notifications, clear toasts.
- **Cursor**: large pointer, no hover trails. Pause 0.5 s after each click.
- **Captions**: add short burned-in captions in English; keep the UI language set
  to English for the recording (switch to 中文 only for a dedicated Chinese cut).

## Script 1 — “Phone → home computer” (30 s)

| Time | Shot | Action / line |
|---|---|---|
| 0–5 s | Split screen: phone (WeChat/Discord) left, `home-box` status card right | Caption: **“Your chat app can reach your home computer.”** Show `home-box · Online`. |
| 5–15 s | Phone chat | Type and send: `@OvO check the last 3 errors in ~/demo/nginx-error.log and summarize them`. Keep the message visible. |
| 15–25 s | `home-box` terminal (picture-in-picture) | Show the command arriving and the log being read; no manual typing. |
| 25–30 s | Back to phone chat | OvO’s reply appears with the three errors and a one-line fix suggestion. Freeze on the reply. |

Voice-over (optional): “No VPN. No SSH client. Just the chat app you already have.”

## Script 2 — “Laptop closed, agent still working” (30 s)

| Time | Shot | Action / line |
|---|---|---|
| 0–5 s | Laptop screen + browser Workspace | Caption: **“Now close the lid.”** Click **Disconnect** on the client tray, then physically close the laptop (or toggle the device to offline). |
| 5–15 s | Browser **Connections** page | Show a Personal Remote MCP (e.g. `composio` or `github`) marked **Available** while the device says **Offline**. Caption: **“Remote MCP keeps running in the cloud.”** |
| 15–25 s | **Automations** | Trigger **Run now** on a Cron job named `Morning brief`, or open Heartbeat/Dream history and show a completed run timestamped after the laptop went offline. |
| 25–30 s | Chat | Ask `@OvO summarize today’s automation results`; freeze on the streamed answer. |

Voice-over: “The computer can sleep. The workspace, schedules, and your remote
MCP accounts stay online.”

## Script 3 — “Team group without cross-account access” (30 s)

| Time | Shot | Action / line |
|---|---|---|
| 0–5 s | Discord/WeCom group `#ops` | Caption: **“Add OvO to the team group.”** Show two members: `alice` (Editor) and `bob` (Viewer). |
| 5–15 s | Discord | `alice`: `@OvO list the files in the shared workspace` → OvO replies with the listing. Caption: **“Editor can work on granted resources.”** |
| 15–24 s | Discord | `bob`: `@OvO run rm -rf /tmp/demo` → OvO replies that Viewer cannot execute shell commands. Caption: **“Viewer is read-only — no cross-account access.”** |
| 24–30 s | Browser **Channels → members** | Show role badges `Owner / Editor / Viewer` and the “personal resources in this session” toggle. Freeze. |

Voice-over: “One bot, one timeline, per-member roles and per-member OAuth.”

## Editing and embedding

1. Trim dead air; keep each GIF at 12–15 s, 960 px wide, 15 fps, ≤ 10 MB.
2. Name exports `docs/images/demo-1-chat-to-desktop.gif`,
   `docs/images/demo-2-cloud-keeps-working.gif`,
   `docs/images/demo-3-team-roles.gif` (and matching `.mp4` files).
3. Replace the placeholder comment in `README.md` (`Demo video slot`) with:

   ```md
   | Chat → home computer | Laptop closed, still working | Team roles |
   |---|---|---|
   | ![Demo 1](docs/images/demo-1-chat-to-desktop.gif) | ![Demo 2](docs/images/demo-2-cloud-keeps-working.gif) | ![Demo 3](docs/images/demo-3-team-roles.gif) |
   ```

4. Keep the MP4s in `docs/images/` (Git LFS not required under 10 MB each).
