"""M4-PR3: `ovo` CLI tests over httpx.MockTransport."""

from __future__ import annotations

import json
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from openoctopus_client import ovo_cli

Route = Callable[[httpx.Request], httpx.Response]


def json_response(body: Any, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code, json=body, headers={"Content-Type": "application/json"}
    )


def text_response(body: str, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, text=body, headers={"Content-Type": "text/plain"})


def me_response(email: str = "cli@test.com", name: str = "CLI") -> httpx.Response:
    return json_response({"email": email, "name": name})


class RecordingTransport:
    """MockTransport that records requests and dispatches canned routes."""

    def __init__(self, routes: dict[tuple[str, str], Route]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict[str, Any]] = []
        self._transport = httpx.MockTransport(self._handle)

    @property
    def transport(self) -> httpx.MockTransport:
        return self._transport

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method in {"POST", "PUT", "PATCH"} and request.content:
            try:
                parsed = json.loads(request.content)
                self.bodies.append(parsed if isinstance(parsed, dict) else {"_raw": parsed})
            except ValueError:
                self.bodies.append({})
        else:
            self.bodies.append({})
        key = (request.method, request.url.path)
        route = self.routes.get(key)
        if route is None:
            # Allow prefix routes for generated identifiers (e.g. session ids).
            for (method, prefix), candidate in self.routes.items():
                if (
                    prefix.endswith("/")
                    and method == request.method
                    and request.url.path.startswith(prefix)
                ):
                    route = candidate
                    break
        if route is None:
            return json_response({"code": "not_found", "message": f"No route for {key}"}, 404)
        return route(request)

    def header(self, index: int, name: str) -> str | None:
        value: str | None = self.requests[index].headers.get(name)
        return value

    def query(self, index: int) -> dict[str, str]:
        return dict(self.requests[index].url.params)


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ovo.json"
    monkeypatch.setattr(ovo_cli, "CONFIG_PATH", path)
    monkeypatch.delenv("OVO_URL", raising=False)
    monkeypatch.delenv("OVO_TOKEN", raising=False)
    return path


def run_cli(argv: list[str], transport: RecordingTransport) -> int:
    return ovo_cli.main(argv, transport=transport.transport)


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------


def test_auth_login_saves_config_with_private_permissions(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = RecordingTransport(
        {("GET", "/api/me"): lambda request: me_response()}
    )
    code = run_cli(
        ["auth", "login", "--url", "https://ov.test", "--token", "ovo_pat_secret123"],
        transport,
    )
    assert code == 0
    assert "cli@test.com" in capsys.readouterr().out

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved == {"url": "https://ov.test", "token": "ovo_pat_secret123"}
    if sys.platform != "win32":
        # Windows does not enforce POSIX file modes; the CLI still calls chmod.
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert transport.header(0, "authorization") == "Bearer ovo_pat_secret123"


def test_auth_login_rejects_token_without_prefix(config_path: Path) -> None:
    transport = RecordingTransport({})
    code = run_cli(["auth", "login", "--url", "https://ov.test", "--token", "nope"], transport)
    assert code == 1
    assert not config_path.exists()


def test_auth_status_reports_reachability(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_status")
    transport = RecordingTransport(
        {("GET", "/api/me"): lambda request: me_response()}
    )
    code = run_cli(["auth", "status", "--json"], transport)
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["reachable"] is True
    assert payload["token_prefix"] == "ovo_pat_stat"
    assert payload["user"]["email"] == "cli@test.com"


def test_auth_logout_removes_config(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_logout")
    transport = RecordingTransport({})
    code = run_cli(["auth", "logout", "--json"], transport)
    assert code == 0
    assert json.loads(capsys.readouterr().out) == {"removed": True}
    assert not config_path.exists()


# ---------------------------------------------------------------------------
# status & devices
# ---------------------------------------------------------------------------


def test_status_uses_env_overrides(
    config_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OVO_URL", "https://env.test")
    monkeypatch.setenv("OVO_TOKEN", "ovo_pat_env")
    transport = RecordingTransport(
        {
            ("GET", "/api/me"): lambda request: json_response(
                {"email": "env@test.com", "name": "Env", "is_admin": False, "timezone": "UTC"}
            ),
            ("GET", "/api/devices"): lambda request: json_response(
                [{"name": "laptop", "online": True, "role": "owner", "created_at": "2026-01-01"}]
            ),
        }
    )
    code = run_cli(["status", "--json"], transport)
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["account"]["email"] == "env@test.com"
    assert payload["devices_total"] == 1
    assert payload["devices_online"] == 1
    assert transport.requests[0].url.host == "env.test"
    assert transport.header(0, "authorization") == "Bearer ovo_pat_env"


def test_status_requires_configuration(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = RecordingTransport({})
    code = run_cli(["status"], transport)
    assert code == 1
    assert "No server URL configured" in capsys.readouterr().err


def test_devices_list_renders_table(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_devices")
    transport = RecordingTransport(
        {
            ("GET", "/api/devices"): lambda request: json_response(
                [
                    {
                        "name": "laptop",
                        "online": False,
                        "role": "owner",
                        "token_hint": "ab12",
                        "created_at": "2026-01-01",
                    }
                ]
            )
        }
    )
    code = run_cli(["devices", "list"], transport)
    assert code == 0
    out = capsys.readouterr().out
    assert "laptop" in out
    assert "offline" in out
    assert "NAME" in out


# ---------------------------------------------------------------------------
# plugins
# ---------------------------------------------------------------------------


def test_plugins_catalog_and_list(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_plugins")
    catalog = [
        {
            "plugin_id": "exa",
            "display_name": "Exa",
            "kind": "native",
            "auth_kind": "static",
            "enabled": True,
            "status": "ready",
        },
        {
            "plugin_id": "google_workspace",
            "display_name": "Google",
            "kind": "remote_mcp",
            "auth_kind": "oauth",
            "enabled": False,
            "status": "not_installed",
        },
    ]
    transport = RecordingTransport(
        {("GET", "/api/plugins"): lambda request: json_response(catalog)}
    )
    code = run_cli(["plugins", "catalog", "--json"], transport)
    assert code == 0
    assert json.loads(capsys.readouterr().out) == catalog

    code = run_cli(["plugins", "list"], transport)
    assert code == 0
    out = capsys.readouterr().out
    assert "exa" in out
    assert "google_workspace" not in out


def test_plugins_enable_prints_oauth_login_link(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_oauth")
    transport = RecordingTransport(
        {
            ("POST", "/api/plugins/google_workspace/enable"): lambda request: json_response(
                {
                    "plugin_id": "google_workspace",
                    "enabled": True,
                    "installed": True,
                    "status": "login_required",
                    "connection_ids": ["c1"],
                    "requires_login": True,
                }
            ),
            ("GET", "/api/mcp/connections"): lambda request: json_response(
                [{"id": "c1", "revision": 3}]
            ),
            ("POST", "/api/mcp/connections/c1/authorize"): lambda request: json_response(
                {"attempt_id": "att-1"}
            ),
            ("GET", "/api/mcp/authorizations/att-1"): lambda request: json_response(
                {"id": "att-1", "kind": "oauth", "url": "https://login.example/authorize?state=x"}
            ),
        }
    )
    code = run_cli(["plugins", "enable", "google_workspace"], transport)
    assert code == 0
    out = capsys.readouterr().out
    assert "https://login.example/authorize?state=x" in out
    assert transport.bodies[0] == {"enabled": True}
    assert transport.bodies[2] == {"revision": 3}


def test_plugins_disable_patches_enabled_false(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_disable")
    transport = RecordingTransport(
        {
            ("PATCH", "/api/plugins/exa"): lambda request: json_response(
                {"plugin_id": "exa", "status": "disabled"}
            )
        }
    )
    code = run_cli(["plugins", "disable", "exa"], transport)
    assert code == 0
    assert transport.bodies[0] == {"enabled": False}
    assert "disabled" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# skills
# ---------------------------------------------------------------------------


def test_skills_list_and_get(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_skills")
    transport = RecordingTransport(
        {
            ("GET", "/api/skills"): lambda request: json_response(
                {
                    "items": [
                        {
                            "name": "demo",
                            "origin": "personal",
                            "group": "general",
                            "always_on": False,
                            "description": "Demo",
                            "editable": True,
                        }
                    ]
                }
            ),
            ("GET", "/api/skills/demo"): lambda request: json_response(
                {
                    "name": "demo",
                    "origin": "personal",
                    "group": None,
                    "always_on": False,
                    "description": "Demo",
                    "content": "---\nname: demo\n---\nDo things.",
                    "etag": "e1",
                }
            ),
        }
    )
    code = run_cli(["skills", "list"], transport)
    assert code == 0
    assert "demo" in capsys.readouterr().out

    code = run_cli(["skills", "get", "demo"], transport)
    assert code == 0
    assert "Do things." in capsys.readouterr().out


def test_skills_push_parses_frontmatter(
    config_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_push")
    skill_file = tmp_path / "SKILL.md"
    skill_file.write_text(
        "---\nname: pushed-skill\ndescription: From frontmatter\n"
        "group: research\nalways_on: true\n---\nPushed body.\n",
        encoding="utf-8",
    )
    transport = RecordingTransport(
        {
            ("PUT", "/api/skills/pushed-skill"): lambda request: json_response(
                {"item": {"name": "pushed-skill"}, "etag": "e2"}
            )
        }
    )
    code = run_cli(["skills", "push", str(skill_file)], transport)
    assert code == 0
    assert transport.bodies[0] == {
        "description": "From frontmatter",
        "group": "research",
        "always_on": True,
        "body": "Pushed body.",
    }


def test_skills_push_requires_description(
    config_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_push2")
    skill_file = tmp_path / "plain.md"
    skill_file.write_text("Just a body.\n", encoding="utf-8")
    transport = RecordingTransport({})
    code = run_cli(["skills", "push", str(skill_file)], transport)
    assert code == 1
    assert "description is required" in capsys.readouterr().err


def test_skills_delete_requires_yes(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_del")
    transport = RecordingTransport(
        {("DELETE", "/api/skills/demo"): lambda request: httpx.Response(204)}
    )
    code = run_cli(["skills", "delete", "demo"], transport)
    assert code == 1
    assert "--yes" in capsys.readouterr().err

    code = run_cli(["skills", "delete", "demo", "--yes"], transport)
    assert code == 0


# ---------------------------------------------------------------------------
# soul
# ---------------------------------------------------------------------------


def test_soul_get_and_set_round_trip(
    config_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_soul")
    soul_file = tmp_path / "SOUL.md"
    soul_file.write_text("# New persona\nBe kind.\n", encoding="utf-8")
    transport = RecordingTransport(
        {
            ("GET", "/api/workspace/files/SOUL.md"): lambda request: text_response(
                "# Old persona\n"
            ),
            ("PUT", "/api/workspace/files/SOUL.md"): lambda request: json_response(
                {"size": 24, "etag": "etag-9", "created": False}
            ),
        }
    )
    code = run_cli(["soul", "get"], transport)
    assert code == 0
    assert "# Old persona" in capsys.readouterr().out
    assert transport.query(0) == {"openoctopus_device": "server"}

    code = run_cli(["soul", "set", str(soul_file)], transport)
    assert code == 0
    assert transport.requests[1].content == soul_file.read_bytes()
    assert "updated" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cron
# ---------------------------------------------------------------------------


def test_cron_create_schedules(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_cron")
    transport = RecordingTransport(
        {
            ("POST", "/api/cron"): lambda request: json_response(
                {"id": "job-1", "name": "Daily", "next_fire_at": "2026-01-01"}
            )
        }
    )
    code = run_cli(
        [
            "cron", "create", "--name", "Daily", "--schedule", "cron:0 9 * * *",
            "--tz", "Asia/Shanghai", "--prompt", "Summarize",
        ],
        transport,
    )
    assert code == 0
    assert transport.bodies[0] == {
        "message": "Summarize",
        "name": "Daily",
        "cron_expr": "0 9 * * *",
        "tz": "Asia/Shanghai",
    }

    code = run_cli(["cron", "create", "--schedule", "every:3600", "--prompt", "Ping"], transport)
    assert code == 0
    assert transport.bodies[1] == {"message": "Ping", "every_seconds": 3600}


def test_cron_create_rejects_unknown_schedule(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_cron2")
    transport = RecordingTransport({})
    code = run_cli(["cron", "create", "--schedule", "whenever", "--prompt", "x"], transport)
    assert code == 1
    assert "every:" in capsys.readouterr().err


def test_cron_list_and_delete(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_cron3")
    transport = RecordingTransport(
        {
            ("GET", "/api/cron"): lambda request: json_response(
                {
                    "items": [
                        {
                            "id": "job-1",
                            "name": "Daily",
                            "schedule": {"type": "every", "every_seconds": 3600},
                            "next_fire_at": "2026-01-01",
                        }
                    ],
                    "next_offset": None,
                }
            ),
            ("DELETE", "/api/cron/job-1"): lambda request: httpx.Response(204),
        }
    )
    code = run_cli(["cron", "list"], transport)
    assert code == 0
    assert "every 3600s" in capsys.readouterr().out

    code = run_cli(["cron", "delete", "job-1"], transport)
    assert code == 0


# ---------------------------------------------------------------------------
# memory
# ---------------------------------------------------------------------------


def test_memory_list_and_search(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_memory")
    transport = RecordingTransport(
        {
            ("GET", "/api/memory"): lambda request: json_response(
                {"paths": ["u/main"], "next_offset": None}
            ),
            ("GET", "/api/memory/u/main"): lambda request: json_response(
                {"path": "u/main", "content": "Hello world note", "version": "1"}
            ),
        }
    )
    code = run_cli(["memory", "list"], transport)
    assert code == 0
    assert "u/main" in capsys.readouterr().out

    code = run_cli(["memory", "search", "hello"], transport)
    assert code == 0
    assert "u/main" in capsys.readouterr().out

    code = run_cli(["memory", "search", "missing"], transport)
    assert code == 0
    assert "No memory matches" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# chat
# ---------------------------------------------------------------------------


def test_chat_send_streams_reply(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_chat")
    ndjson = "\n".join(
        json.dumps(event)
        for event in [
            {"type": "message_accepted", "message_id": "m1", "disposition": "started",
             "created_session": True},
            {"type": "turn_started", "turn_id": "t1", "message_ids": ["m1"]},
            {"type": "token_delta", "turn_id": "t1", "channel": "text", "text": "Hello "},
            {"type": "token_delta", "turn_id": "t1", "channel": "text", "text": "world!"},
            {"type": "turn_finished", "turn_id": "t1", "status": "completed"},
        ]
    ) + "\n"
    transport = RecordingTransport(
        {("POST", "/api/sessions/sess-1/messages"): lambda request: text_response(ndjson)}
    )
    code = run_cli(["chat", "send", "hi", "--session", "sess-1"], transport)
    assert code == 0
    out = capsys.readouterr().out
    assert "Hello world!" in out
    assert "[session created: sess-1]" not in out
    assert transport.bodies[0] == {"content": [{"type": "text", "text": "hi"}], "attachments": []}


def test_chat_send_creates_session_and_reports_it(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_chat2")
    ndjson = "\n".join(
        json.dumps(event)
        for event in [
            {"type": "message_accepted", "message_id": "m1", "disposition": "started",
             "created_session": True},
            {"type": "token_delta", "turn_id": "t1", "channel": "text", "text": "ok"},
            {"type": "turn_finished", "turn_id": "t1", "status": "completed"},
        ]
    ) + "\n"
    transport = RecordingTransport(
        {("POST", "/api/sessions/"): lambda request: text_response(ndjson)}
    )
    code = run_cli(["chat", "send", "hi"], transport)
    assert code == 0
    out = capsys.readouterr().out
    assert "[session created:" in out

    # The recorded path carries the generated session id.
    assert transport.requests[0].url.path.startswith("/api/sessions/")


def test_chat_send_json_emits_jsonl(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_chat3")
    ndjson = "\n".join(
        json.dumps(event)
        for event in [
            {"type": "message_accepted", "message_id": "m1", "disposition": "started",
             "created_session": False},
            {"type": "token_delta", "turn_id": "t1", "channel": "text", "text": "hello"},
            {"type": "turn_finished", "turn_id": "t1", "status": "completed"},
        ]
    ) + "\n"
    transport = RecordingTransport(
        {("POST", "/api/sessions/sess-9/messages"): lambda request: text_response(ndjson)}
    )
    code = run_cli(
        ["chat", "send", "hi", "--session", "sess-9", "--effort", "high", "--json"], transport
    )
    assert code == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert {event["type"] for event in events} >= {"token_delta", "turn_finished"}
    assert transport.bodies[0]["effort"] == "high"


def test_chat_send_fails_on_error_status(
    config_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_chat4")
    transport = RecordingTransport(
        {
            ("POST", "/api/sessions/sess-1/messages"): lambda request: json_response(
                {"code": "auth_forbidden", "message": "nope"}, 403
            )
        }
    )
    code = run_cli(["chat", "send", "hi", "--session", "sess-1"], transport)
    assert code == 1
    assert "nope" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------


def test_audit_list_renders_entries(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ovo_cli.save_config("https://ov.test", "ovo_pat_audit")
    transport = RecordingTransport(
        {
            ("GET", "/api/audit/self"): lambda request: json_response(
                {
                    "items": [
                        {
                            "id": "a1",
                            "user_id": "u1",
                            "session_id": None,
                            "actor_kind": "agent",
                            "action": "soul.update",
                            "target_type": "soul",
                            "target_id": None,
                            "summary": "Updated personal SOUL.md",
                            "status": "ok",
                            "created_at": "2026-01-01T00:00:00Z",
                        }
                    ],
                    "next_offset": None,
                }
            )
        }
    )
    code = run_cli(["audit", "list"], transport)
    assert code == 0
    out = capsys.readouterr().out
    assert "soul.update" in out
    assert transport.query(0) == {"limit": "20", "offset": "0"}

    code = run_cli(["audit", "list", "--limit", "5", "--json"], transport)
    assert code == 0
    items = json.loads(capsys.readouterr().out)
    assert items[0]["action"] == "soul.update"
    assert transport.query(1) == {"limit": "5", "offset": "0"}
