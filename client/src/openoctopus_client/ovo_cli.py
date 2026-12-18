"""`ovo` — the OpenOctopus terminal control plane (M4-PR3).

A pure-stdlib argparse CLI (plus the existing ``httpx`` dependency) that
drives the OpenOctopus HTTP API with a Personal Access Token:

    ovo auth login --url https://openoctopus.yzzyc.workers.dev --token ovo_pat_...
    ovo status --json
    ovo chat send "@ovo status" --json

Credentials live in ``~/.config/openoctopus/ovo.json`` (mode 0600) and can be
overridden per invocation with ``OVO_URL`` / ``OVO_TOKEN``. Every subcommand
supports ``--json``: humans get aligned tables, scripts and external agents get
machine-readable JSON (or JSONL for streaming chat).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

CONFIG_PATH = Path.home() / ".config" / "openoctopus" / "ovo.json"
ENV_URL = "OVO_URL"
ENV_TOKEN = "OVO_TOKEN"
TOKEN_PREFIX = "ovo_pat_"

EFFORT_LEVELS = ("off", "low", "medium", "high", "xhigh", "max")
DEFAULT_TIMEOUT_SECONDS = 30.0
CHAT_READ_TIMEOUT_SECONDS = 300.0
OAUTH_POLL_INTERVAL_SECONDS = 0.5
OAUTH_POLL_DEADLINE_SECONDS = 15.0

_MEMORY_SCAN_LIMIT = 100


class OvoError(RuntimeError):
    """A user-facing CLI failure with a stable message."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _read_config_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    url = data.get("url")
    token = data.get("token")
    result: dict[str, str] = {}
    if isinstance(url, str) and url:
        result["url"] = url
    if isinstance(token, str) and token:
        result["token"] = token
    return result


def load_config(path: Path | None = None) -> dict[str, str]:
    """Read the stored CLI configuration (env vars override at use time)."""
    return _read_config_file(path or CONFIG_PATH)


def save_config(url: str, token: str, path: Path | None = None) -> None:
    target = path or CONFIG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"url": url, "token": token}, indent=2), encoding="utf-8")
    try:
        target.chmod(0o600)
    except OSError:
        pass


def remove_config(path: Path | None = None) -> bool:
    target = path or CONFIG_PATH
    if target.is_file():
        target.unlink()
        return True
    return False


def resolve_credentials(
    overrides: argparse.Namespace, path: Path | None = None
) -> tuple[str, str]:
    config = load_config(path)
    url = (
        getattr(overrides, "url", None)
        or os.environ.get(ENV_URL)
        or config.get("url")
    )
    token = (
        getattr(overrides, "token", None)
        or os.environ.get(ENV_TOKEN)
        or config.get("token")
    )
    if not url:
        raise OvoError(
            f"No server URL configured. Run `ovo auth login --url <url> --token <ovo_pat_...>` "
            f"or set {ENV_URL}."
        )
    if not token:
        raise OvoError(
            f"No token configured. Run `ovo auth login --url <url> --token <ovo_pat_...>` "
            f"or set {ENV_TOKEN}."
        )
    url = str(url).rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise OvoError(f"Server URL must be http(s): {url}")
    return url, str(token)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def build_client(
    url: str,
    token: str,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout: httpx.Timeout | None = None,
) -> httpx.Client:
    return httpx.Client(
        base_url=url,
        headers={"Authorization": f"Bearer {token}"},
        transport=transport,
        timeout=timeout or httpx.Timeout(DEFAULT_TIMEOUT_SECONDS),
    )


def _raise_for_response(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    code = "request_failed"
    message = f"Request failed ({response.status_code})"
    try:
        body = response.json()
        if isinstance(body, dict):
            code = str(body.get("code", code))
            message = str(body.get("message", message))
    except ValueError:
        pass
    raise OvoError(f"[{code}] {message}")


def request_json(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    json_body: Any | None = None,
    params: dict[str, Any] | None = None,
) -> Any:
    response = client.request(method, path, json=json_body, params=params)
    _raise_for_response(response)
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


def request_text(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
) -> str:
    response = client.request(method, path, params=params)
    _raise_for_response(response)
    return response.text


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def emit_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def print_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    if not rows:
        print("(empty)")
        return
    text_rows = [[str(value) for value in row] for row in rows]
    widths = [
        max(len(headers[index]), max(len(row[index]) for row in text_rows))
        for index in range(len(headers))
    ]
    header_line = "  ".join(head.ljust(widths[index]) for index, head in enumerate(headers))
    print(header_line)
    print("  ".join("-" * width for width in widths))
    for row in text_rows:
        print("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)))


def _format_dt(value: Any) -> str:
    return str(value) if value else "-"


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------


def cmd_auth_login(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url = str(args.url).rstrip("/")
    token = str(args.token).strip()
    if not url.startswith(("http://", "https://")):
        raise OvoError(f"Server URL must be http(s): {url}")
    if not token.startswith(TOKEN_PREFIX):
        raise OvoError(f"Token must start with '{TOKEN_PREFIX}' (create one in the web app).")
    client = build_client(url, token, transport=transport)
    try:
        me = request_json(client, "GET", "/api/me")
    finally:
        client.close()
    save_config(url, token, path=None)
    if args.json:
        emit_json({"logged_in_as": me, "config_path": str(CONFIG_PATH)})
        return
    print(f"Logged in as {me.get('email')} ({me.get('name')}).")
    print("Configuration saved with mode 0600.")


def cmd_auth_status(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    config = load_config(None)
    url = getattr(args, "url", None) or os.environ.get(ENV_URL) or config.get("url")
    token = getattr(args, "token", None) or os.environ.get(ENV_TOKEN) or config.get("token")
    reachable = False
    me: dict[str, Any] | None = None
    error: str | None = None
    if url and token:
        client = build_client(str(url).rstrip("/"), str(token), transport=transport)
        try:
            me = request_json(client, "GET", "/api/me")
            reachable = True
        except OvoError as exc:
            error = str(exc)
        finally:
            client.close()
    if args.json:
        emit_json(
            {
                "url": url,
                "token_prefix": token[:12] if token else None,
                "reachable": reachable,
                "user": me,
                "error": error,
            }
        )
        return
    print(f"Server:  {url or '(not configured)'}")
    print(f"Token:   {(token[:12] + '...') if token else '(not configured)'}")
    print(f"Status:  {'reachable' if reachable else 'unreachable'}")
    if me:
        print(f"Account: {me.get('name')} <{me.get('email')}>")
    if error:
        print(f"Error:   {error}")


def cmd_auth_logout(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    del transport
    removed = remove_config(None)
    if args.json:
        emit_json({"removed": removed})
        return
    print("Logged out." if removed else "No stored configuration to remove.")


# ---------------------------------------------------------------------------
# status / devices
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        me = request_json(client, "GET", "/api/me")
        devices = request_json(client, "GET", "/api/devices")
    finally:
        client.close()
    device_list = devices if isinstance(devices, list) else []
    online = sum(1 for device in device_list if device.get("online"))
    summary = {
        "account": me,
        "devices_total": len(device_list),
        "devices_online": online,
    }
    if args.json:
        emit_json(summary)
        return
    print(f"Account: {me.get('name')} <{me.get('email')}>")
    print(f"Admin:   {me.get('is_admin')}")
    print(f"Timezone: {me.get('timezone')}")
    print(f"Devices: {online} online / {len(device_list)} total")


def cmd_devices_list(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        devices = request_json(client, "GET", "/api/devices")
    finally:
        client.close()
    if getattr(args, "json", False):
        emit_json(devices)
        return
    rows = [
        [
            device.get("name"),
            "online" if device.get("online") else "offline",
            device.get("role"),
            device.get("token_hint"),
            _format_dt(device.get("created_at")),
        ]
        for device in devices or []
    ]
    print_table(["NAME", "STATE", "ROLE", "TOKEN HINT", "CREATED"], rows)


# ---------------------------------------------------------------------------
# plugins
# ---------------------------------------------------------------------------


def cmd_plugins_catalog(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        plugins = request_json(client, "GET", "/api/plugins")
    finally:
        client.close()
    if args.json:
        emit_json(plugins)
        return
    rows = [
        [
            plugin.get("plugin_id"),
            plugin.get("display_name"),
            plugin.get("kind"),
            plugin.get("auth_kind"),
            "yes" if plugin.get("enabled") else "no",
            plugin.get("status"),
        ]
        for plugin in plugins or []
    ]
    print_table(["PLUGIN", "NAME", "KIND", "AUTH", "ENABLED", "STATUS"], rows)


def cmd_plugins_list(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        plugins = request_json(client, "GET", "/api/plugins")
    finally:
        client.close()
    enabled = [plugin for plugin in (plugins or []) if plugin.get("enabled")]
    if args.json:
        emit_json(enabled)
        return
    rows = [
        [plugin.get("plugin_id"), plugin.get("display_name"), plugin.get("status")]
        for plugin in enabled
    ]
    print_table(["PLUGIN", "NAME", "STATUS"], rows)


def _connection_revision(client: httpx.Client, connection_id: Any) -> int:
    try:
        connections = request_json(client, "GET", "/api/mcp/connections")
        for connection in connections or []:
            if isinstance(connection, dict) and str(connection.get("id")) == str(connection_id):
                return int(connection.get("revision", 1))
    except (OvoError, ValueError, TypeError):
        pass
    return 1


def _authorize_login_url(client: httpx.Client, connection_ids: Sequence[Any]) -> str | None:
    """Follow the REST OAuth flow to obtain a clickable login URL."""
    if not connection_ids:
        return None
    connection_id = connection_ids[0]
    attempt = request_json(
        client,
        "POST",
        f"/api/mcp/connections/{connection_id}/authorize",
        json_body={"revision": _connection_revision(client, connection_id)},
    )
    attempt_id = attempt.get("attempt_id") if isinstance(attempt, dict) else None
    if not attempt_id:
        return None
    deadline = time.monotonic() + OAUTH_POLL_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        view = request_json(client, "GET", f"/api/mcp/authorizations/{attempt_id}")
        url = view.get("url") if isinstance(view, dict) else None
        if isinstance(url, str) and url:
            return url
        time.sleep(OAUTH_POLL_INTERVAL_SECONDS)
    return None


def cmd_plugins_enable(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        result = request_json(
            client,
            "POST",
            f"/api/plugins/{quote(args.plugin_id)}/enable",
            json_body={"enabled": True},
        )
        authorization_url: str | None = None
        if isinstance(result, dict) and result.get("requires_login"):
            authorization_url = _authorize_login_url(client, result.get("connection_ids") or [])
        if args.json:
            emit_json({**(result or {}), "authorization_url": authorization_url})
            return
        print(f"Plugin '{args.plugin_id}': {result.get('status') if result else 'unknown'}")
        if authorization_url:
            print(f"Complete the login here:\n{authorization_url}")
        elif result and result.get("requires_login"):
            print("Login required — finish it on the web app's Connections page.")
    finally:
        client.close()


def cmd_plugins_disable(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        item = request_json(
            client, "PATCH", f"/api/plugins/{quote(args.plugin_id)}", json_body={"enabled": False}
        )
        if args.json:
            emit_json(item)
            return
        print(f"Plugin '{args.plugin_id}' disabled ({item.get('status') if item else 'unknown'}).")
    finally:
        client.close()


# ---------------------------------------------------------------------------
# skills
# ---------------------------------------------------------------------------


def cmd_skills_list(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        page = request_json(client, "GET", "/api/skills")
    finally:
        client.close()
    items = page.get("items", []) if isinstance(page, dict) else page or []
    if args.json:
        emit_json(items)
        return
    rows = [
        [
            skill.get("name"),
            skill.get("origin"),
            skill.get("group"),
            "yes" if skill.get("always_on") else "no",
            skill.get("description"),
        ]
        for skill in items
    ]
    print_table(["NAME", "ORIGIN", "GROUP", "ALWAYS-ON", "DESCRIPTION"], rows)


def cmd_skills_get(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        skill = request_json(client, "GET", f"/api/skills/{quote(args.name)}")
    finally:
        client.close()
    if args.json:
        emit_json(skill)
        return
    print(f"# {skill.get('name')}  ({skill.get('origin')})")
    print(f"description: {skill.get('description')}")
    print(f"group: {skill.get('group') or '-'}   always_on: {skill.get('always_on')}")
    print()
    print(skill.get("content", ""))


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Minimal YAML-frontmatter parser (no external dependency)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            raw = "\n".join(lines[1:index])
            body = "\n".join(lines[index + 1 :])
            fields: dict[str, str] = {}
            for line in raw.splitlines():
                if ":" in line:
                    key, _, value = line.partition(":")
                    fields[key.strip().lower()] = value.strip().strip("'\"")
            return fields, body
    return {}, text


def cmd_skills_push(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    source = Path(args.path).expanduser()
    if not source.is_file():
        raise OvoError(f"Skill file not found: {source}")
    text = source.read_text(encoding="utf-8")
    frontmatter, body = _parse_frontmatter(text)

    name = args.name or frontmatter.get("name") or source.stem
    description = args.description or frontmatter.get("description") or ""
    group = args.group if args.group is not None else frontmatter.get("group") or None
    always_on = bool(args.always_on) or frontmatter.get("always_on", "").lower() == "true"
    body = body.strip()

    if not description:
        raise OvoError(
            "Skill description is required: add a `description:` frontmatter "
            "field or pass --description."
        )
    if not body:
        raise OvoError("Skill body is empty: the Markdown instructions must not be blank.")

    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        result = request_json(
            client,
            "PUT",
            f"/api/skills/{quote(name)}",
            json_body={
                "description": description,
                "group": group or None,
                "always_on": always_on,
                "body": body,
            },
        )
        if args.json:
            emit_json(result)
            return
        print(f"Skill '{name}' saved (etag {result.get('etag') if result else '-'}).")
    finally:
        client.close()


def cmd_skills_delete(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    if not args.yes:
        raise OvoError("Refusing to delete without --yes. Re-run with --yes to confirm.")
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        request_json(client, "DELETE", f"/api/skills/{quote(args.name)}")
        if args.json:
            emit_json({"deleted": True, "name": args.name})
            return
        print(f"Skill '{args.name}' deleted.")
    finally:
        client.close()


# ---------------------------------------------------------------------------
# soul
# ---------------------------------------------------------------------------


def cmd_soul_get(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        content = request_text(
            client, "GET", "/api/workspace/files/SOUL.md", params={"openoctopus_device": "server"}
        )
    finally:
        client.close()
    if args.json:
        emit_json({"path": "SOUL.md", "content": content})
        return
    print(content)


def cmd_soul_set(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    source = Path(args.path).expanduser()
    if not source.is_file():
        raise OvoError(f"SOUL file not found: {source}")
    data = source.read_bytes()
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        response = client.put(
            "/api/workspace/files/SOUL.md",
            params={"openoctopus_device": "server"},
            content=data,
            headers={"Content-Type": "application/octet-stream"},
        )
        _raise_for_response(response)
        metadata = response.json() if response.content else {}
        if args.json:
            emit_json({"written": True, "path": "SOUL.md", "metadata": metadata})
            return
        print(f"SOUL.md updated ({metadata.get('size', len(data))} bytes).")
    finally:
        client.close()


# ---------------------------------------------------------------------------
# cron
# ---------------------------------------------------------------------------


def _cron_body(args: argparse.Namespace) -> dict[str, Any]:
    schedule = str(args.schedule)
    body: dict[str, Any] = {"message": args.prompt}
    if args.name:
        body["name"] = args.name
    if schedule.startswith("every:"):
        body["every_seconds"] = int(schedule.split(":", 1)[1])
    elif schedule.startswith("cron:"):
        body["cron_expr"] = schedule.split(":", 1)[1].strip()
        if args.tz:
            body["tz"] = args.tz
    elif schedule.startswith("at:"):
        body["at"] = schedule.split(":", 1)[1].strip()
        if args.tz:
            body["tz"] = args.tz
    else:
        raise OvoError(
            "Schedule must be one of: 'every:<seconds>', 'cron:<5-field expression>', "
            "'at:<ISO datetime>'."
        )
    return body


def cmd_cron_list(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        page = request_json(client, "GET", "/api/cron")
    finally:
        client.close()
    items = page.get("items", []) if isinstance(page, dict) else page or []
    if args.json:
        emit_json(items)
        return
    rows = [
        [
            job.get("id"),
            job.get("name"),
            _schedule_label(job.get("schedule")),
            _format_dt(job.get("next_fire_at")),
        ]
        for job in items
    ]
    print_table(["ID", "NAME", "SCHEDULE", "NEXT FIRE"], rows)


def _schedule_label(schedule: Any) -> str:
    if not isinstance(schedule, dict):
        return str(schedule or "-")
    kind = schedule.get("type")
    if kind == "every":
        return f"every {schedule.get('every_seconds')}s"
    if kind == "cron":
        return f"cron {schedule.get('cron_expr')} ({schedule.get('tz')})"
    if kind == "at":
        return f"at {schedule.get('at')} ({schedule.get('tz')})"
    return json.dumps(schedule, default=str)


def cmd_cron_create(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    body = _cron_body(args)
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        job = request_json(client, "POST", "/api/cron", json_body=body)
        if args.json:
            emit_json(job)
            return
        print(f"Cron job created: {job.get('id')} ({job.get('name')}).")
        print(f"Next fire: {job.get('next_fire_at')}")
    finally:
        client.close()


def cmd_cron_delete(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        request_json(client, "DELETE", f"/api/cron/{quote(args.job_id)}")
        if args.json:
            emit_json({"deleted": True, "id": args.job_id})
            return
        print(f"Cron job '{args.job_id}' deleted.")
    finally:
        client.close()


# ---------------------------------------------------------------------------
# memory
# ---------------------------------------------------------------------------


def cmd_memory_list(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        page = request_json(client, "GET", "/api/memory", params={"limit": args.limit})
    finally:
        client.close()
    paths = page.get("paths", []) if isinstance(page, dict) else page or []
    if args.json:
        emit_json(paths)
        return
    for path in paths:
        print(path)
    if not paths:
        print("(empty)")


def cmd_memory_search(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        page = request_json(client, "GET", "/api/memory", params={"limit": _MEMORY_SCAN_LIMIT})
        paths = page.get("paths", []) if isinstance(page, dict) else page or []
        needle = args.query.lower()
        matches: list[dict[str, Any]] = []
        for path in paths:
            note = request_json(client, "GET", f"/api/memory/{quote(path, safe='/')}")
            content = note.get("content", "") if isinstance(note, dict) else str(note)
            if needle in path.lower() or needle in content.lower():
                matches.append({"path": path, "content": content})
    finally:
        client.close()
    if args.json:
        emit_json(matches)
        return
    if not matches:
        print(f"No memory matches for '{args.query}'.")
        return
    for match in matches:
        excerpt = match["content"][:200].replace("\n", " ")
        print(f"{match['path']}: {excerpt}")


# ---------------------------------------------------------------------------
# chat
# ---------------------------------------------------------------------------


def cmd_chat_send(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    session_id = args.session or str(uuid.uuid4())
    body: dict[str, Any] = {
        "content": [{"type": "text", "text": args.message}],
        "attachments": [],
    }
    if args.effort:
        body["effort"] = args.effort
    url, token = resolve_credentials(args, None)
    client = build_client(
        url,
        token,
        transport=transport,
        timeout=httpx.Timeout(DEFAULT_TIMEOUT_SECONDS, read=CHAT_READ_TIMEOUT_SECONDS),
    )
    try:
        with client.stream(
            "POST", f"/api/sessions/{quote(session_id)}/messages", json=body
        ) as response:
            if response.status_code >= 400:
                response.read()
                _raise_for_response(response)
            final_status: str | None = None
            created_session = False
            for line in response.iter_lines():
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                event_type = event.get("type")
                if event_type == "message_accepted":
                    created_session = bool(event.get("created_session"))
                elif event_type == "token_delta":
                    if args.json:
                        print(json.dumps(event, ensure_ascii=False))
                    else:
                        text = event.get("text", "")
                        if text:
                            sys.stdout.write(text)
                            sys.stdout.flush()
                elif event_type == "turn_finished":
                    final_status = event.get("status")
                    if args.json:
                        print(json.dumps(event, ensure_ascii=False))
                elif args.json and event_type in {"tool_progress", "message_persisted"}:
                    print(json.dumps(event, ensure_ascii=False))
            if not args.json:
                print()
        if args.json:
            if created_session and not args.session:
                print(json.dumps({"created_session": session_id}, ensure_ascii=False))
            if final_status is None:
                raise OvoError("Chat stream ended without a turn result.")
            return
        if final_status and final_status != "completed":
            raise OvoError(f"Turn finished with status: {final_status}")
        if created_session and not args.session:
            print(f"[session created: {session_id}]")
    finally:
        client.close()


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


def cmd_audit_list(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> None:
    url, token = resolve_credentials(args, None)
    client = build_client(url, token, transport=transport)
    try:
        page = request_json(
            client,
            "GET",
            "/api/audit/self",
            params={"limit": args.limit, "offset": args.offset},
        )
    finally:
        client.close()
    items = page.get("items", []) if isinstance(page, dict) else page or []
    if args.json:
        emit_json(items)
        return
    rows = [
        [
            _format_dt(item.get("created_at")),
            item.get("actor_kind"),
            item.get("action"),
            item.get("target_type"),
            item.get("summary"),
            item.get("status"),
        ]
        for item in items
    ]
    print_table(["WHEN", "ACTOR", "ACTION", "TARGET", "SUMMARY", "STATUS"], rows)


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON instead of tables."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ovo",
        description="OpenOctopus terminal control plane (Personal Access Token required).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def with_credentials(sub: argparse.ArgumentParser) -> argparse.ArgumentParser:
        sub.add_argument("--url", default=None, help="Server URL override (OVO_URL).")
        sub.add_argument("--token", default=None, help="PAT override (OVO_TOKEN).")
        return sub

    auth = subparsers.add_parser("auth", help="Login, status, and logout.")
    auth_sub = auth.add_subparsers(dest="auth_command", required=True)

    login = auth_sub.add_parser("login", help="Save server URL and PAT.")
    login.add_argument("--url", required=True, help="Server URL, e.g. https://openoctopus.yzzyc.workers.dev")
    login.add_argument("--token", required=True, help="Personal Access Token (ovo_pat_...).")
    _add_json(login)

    auth_status = auth_sub.add_parser(
        "status", help="Show configured credentials and reachability."
    )
    with_credentials(auth_status)
    _add_json(auth_status)

    logout = auth_sub.add_parser("logout", help="Remove the stored configuration.")
    _add_json(logout)

    status = subparsers.add_parser("status", help="Account and device summary.")
    with_credentials(status)
    _add_json(status)

    devices = subparsers.add_parser("devices", help="Device operations.")
    devices_sub = devices.add_subparsers(dest="devices_command", required=True)
    devices_list = devices_sub.add_parser("list", help="List paired devices.")
    with_credentials(devices_list)
    _add_json(devices_list)

    plugins = subparsers.add_parser("plugins", help="Plugin catalog and enablement.")
    plugins_sub = plugins.add_subparsers(dest="plugins_command", required=True)
    plugins_catalog = plugins_sub.add_parser("catalog", help="List the plugin catalog.")
    with_credentials(plugins_catalog)
    _add_json(plugins_catalog)
    plugins_list = plugins_sub.add_parser("list", help="List enabled plugins.")
    with_credentials(plugins_list)
    _add_json(plugins_list)
    plugins_enable = plugins_sub.add_parser(
        "enable", help="Enable a plugin preset (OAuth login link when required)."
    )
    plugins_enable.add_argument("plugin_id", help="Plugin id, e.g. google_workspace.")
    with_credentials(plugins_enable)
    _add_json(plugins_enable)
    plugins_disable = plugins_sub.add_parser("disable", help="Disable a plugin.")
    plugins_disable.add_argument("plugin_id", help="Plugin id.")
    with_credentials(plugins_disable)
    _add_json(plugins_disable)

    skills = subparsers.add_parser("skills", help="Personal skill management.")
    skills_sub = skills.add_subparsers(dest="skills_command", required=True)
    skills_list = skills_sub.add_parser("list", help="List skills.")
    with_credentials(skills_list)
    _add_json(skills_list)
    skills_get = skills_sub.add_parser("get", help="Print one skill.")
    skills_get.add_argument("name", help="Skill name.")
    with_credentials(skills_get)
    _add_json(skills_get)
    skills_push = skills_sub.add_parser(
        "push", help="Create or update a skill from a Markdown file."
    )
    skills_push.add_argument("path", help="Path to the skill Markdown file.")
    skills_push.add_argument("--name", default=None, help="Override the skill name.")
    skills_push.add_argument("--description", default=None, help="Override the skill description.")
    skills_push.add_argument("--group", default=None, help="Skill group label.")
    skills_push.add_argument("--always-on", action="store_true", help="Always preload the skill.")
    with_credentials(skills_push)
    _add_json(skills_push)
    skills_delete = skills_sub.add_parser("delete", help="Delete a skill (requires --yes).")
    skills_delete.add_argument("name", help="Skill name.")
    skills_delete.add_argument("--yes", action="store_true", help="Confirm deletion.")
    with_credentials(skills_delete)
    _add_json(skills_delete)

    soul = subparsers.add_parser("soul", help="Read or replace the personal SOUL.md.")
    soul_sub = soul.add_subparsers(dest="soul_command", required=True)
    soul_get = soul_sub.add_parser("get", help="Print SOUL.md.")
    with_credentials(soul_get)
    _add_json(soul_get)
    soul_set = soul_sub.add_parser("set", help="Replace SOUL.md from a Markdown file.")
    soul_set.add_argument("path", help="Path to the new SOUL.md content.")
    with_credentials(soul_set)
    _add_json(soul_set)

    cron = subparsers.add_parser("cron", help="Scheduled agent jobs.")
    cron_sub = cron.add_subparsers(dest="cron_command", required=True)
    cron_list = cron_sub.add_parser("list", help="List cron jobs.")
    with_credentials(cron_list)
    _add_json(cron_list)
    cron_create = cron_sub.add_parser("create", help="Create a cron job.")
    cron_create.add_argument("--name", default=None, help="Job label.")
    cron_create.add_argument(
        "--schedule",
        required=True,
        help="every:<seconds> | cron:<expr> | at:<ISO datetime>",
    )
    cron_create.add_argument("--tz", default=None, help="IANA timezone for cron/at schedules.")
    cron_create.add_argument("--prompt", required=True, help="Task message to run.")
    with_credentials(cron_create)
    _add_json(cron_create)
    cron_delete = cron_sub.add_parser("delete", help="Delete a cron job.")
    cron_delete.add_argument("job_id", help="Cron job id.")
    with_credentials(cron_delete)
    _add_json(cron_delete)

    memory = subparsers.add_parser("memory", help="Long-term memory notes.")
    memory_sub = memory.add_subparsers(dest="memory_command", required=True)
    memory_list = memory_sub.add_parser("list", help="List memory paths.")
    memory_list.add_argument("--limit", type=int, default=100, help="Maximum paths (1-100).")
    with_credentials(memory_list)
    _add_json(memory_list)
    memory_search = memory_sub.add_parser("search", help="Search memory content.")
    memory_search.add_argument("query", help="Case-insensitive substring.")
    memory_search.add_argument("--limit", type=int, default=_MEMORY_SCAN_LIMIT, help="Scan limit.")
    with_credentials(memory_search)
    _add_json(memory_search)

    chat = subparsers.add_parser("chat", help="Send a chat message and stream the reply.")
    chat_sub = chat.add_subparsers(dest="chat_command", required=True)
    chat_send = chat_sub.add_parser("send", help="Send one message (streaming).")
    chat_send.add_argument("message", help="Message text.")
    chat_send.add_argument(
        "--session", default=None, help="Existing session id (new one created otherwise)."
    )
    chat_send.add_argument(
        "--effort", default=None, choices=EFFORT_LEVELS, help="Reasoning effort."
    )
    with_credentials(chat_send)
    _add_json(chat_send)

    audit = subparsers.add_parser("audit", help="Self-management audit trail.")
    audit_sub = audit.add_subparsers(dest="audit_command", required=True)
    audit_list = audit_sub.add_parser("list", help="List recent self-management audit entries.")
    audit_list.add_argument("--limit", type=int, default=20, help="Page size (1-200).")
    audit_list.add_argument("--offset", type=int, default=0, help="Page offset.")
    with_credentials(audit_list)
    _add_json(audit_list)

    return parser


type CommandHandler = Callable[[argparse.Namespace, httpx.BaseTransport | None], None]

_COMMANDS: dict[tuple[str, str | None], CommandHandler] = {
    ("auth", "login"): cmd_auth_login,
    ("auth", "status"): cmd_auth_status,
    ("auth", "logout"): cmd_auth_logout,
    ("status", None): cmd_status,
    ("devices", "list"): cmd_devices_list,
    ("plugins", "catalog"): cmd_plugins_catalog,
    ("plugins", "list"): cmd_plugins_list,
    ("plugins", "enable"): cmd_plugins_enable,
    ("plugins", "disable"): cmd_plugins_disable,
    ("skills", "list"): cmd_skills_list,
    ("skills", "get"): cmd_skills_get,
    ("skills", "push"): cmd_skills_push,
    ("skills", "delete"): cmd_skills_delete,
    ("soul", "get"): cmd_soul_get,
    ("soul", "set"): cmd_soul_set,
    ("cron", "list"): cmd_cron_list,
    ("cron", "create"): cmd_cron_create,
    ("cron", "delete"): cmd_cron_delete,
    ("memory", "list"): cmd_memory_list,
    ("memory", "search"): cmd_memory_search,
    ("chat", "send"): cmd_chat_send,
    ("audit", "list"): cmd_audit_list,
}


def main(argv: Sequence[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command
    subcommand = getattr(args, f"{command}_command", None)
    handler = _COMMANDS.get((command, subcommand))
    if handler is None:  # pragma: no cover - argparse enforces required subcommands
        parser.error(f"unknown command: {command} {subcommand or ''}".strip())
        return 2
    try:
        handler(args, transport)
    except OvoError as exc:
        print(f"ovo: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"ovo: network error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
