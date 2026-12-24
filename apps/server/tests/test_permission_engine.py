"""Unit tests for OpenCode-inspired 4-layer PermissionEngine & fail-closed HITL."""

from __future__ import annotations

from types import SimpleNamespace

from ovo_server.agent.permission_engine import (
    ManagedPolicyRule,
    PermissionEngine,
    PermissionRule,
    redact_sensitive_args,
    scan_shell_command,
)
from ovo_server.agent.runtime import _build_resume_command


def test_request_review_allows_normal_writes_and_safe_shell() -> None:
    engine = PermissionEngine.for_mode("request_review")

    # Everyday file writes & edits should NOT nag with HITL popups
    assert engine.evaluate_tool("write_file", {"file_path": "/workspace/app.py"}).effect == "allow"
    assert engine.evaluate_tool("edit_file", {"file_path": "/device/src/main.ts"}).effect == "allow"
    assert (
        engine.evaluate_tool("read_file", {"file_path": "/workspace/README.md"}).effect == "allow"
    )
    assert (
        engine.evaluate_tool("read_file", {"file_path": "/workspace/.env.example"}).effect
        == "allow"
    )

    # Safe read-only / dev shell commands auto-allow
    assert engine.evaluate_tool("execute", {"command": "git status"}).effect == "allow"
    assert (
        engine.evaluate_tool("execute", {"command": "git diff --stat && pytest -q"}).effect
        == "allow"
    )
    assert engine.evaluate_tool("execute", {"command": "ls -la"}).effect == "allow"
    assert (
        engine.evaluate_tool("execute", {"command": 'echo "a; b" > /tmp/out'}).effect
        == "ask"
    )


def test_request_review_asks_on_secrets_deletes_and_dangerous_shell() -> None:
    engine = PermissionEngine.for_mode("request_review")

    # .env files prompt for approval (like OpenCode)
    assert engine.evaluate_tool("read_file", {"file_path": "/workspace/.env"}).effect == "ask"
    assert engine.evaluate_tool("read_file", {"file_path": "/workspace/.env.local"}).effect == "ask"
    assert engine.evaluate_tool("edit_file", {"file_path": "/workspace/.env.prod"}).effect == "ask"
    assert engine.evaluate_tool("edit_file", {"file_path": "/etc/hosts"}).effect == "ask"
    assert engine.evaluate_tool("edit_file", {"file_path": "//etc/hosts"}).effect == "ask"
    assert engine.evaluate_tool("read_file", {"file_path": ".ssh/id_rsa"}).effect == "ask"

    # Deletes and risky shell commands ask or deny
    assert engine.evaluate_tool("delete", {"file_path": "/workspace/a.py"}).effect == "ask"
    assert engine.evaluate_tool("execute", {"command": "rm -rf /"}).effect == "deny"
    assert (
        engine.evaluate_tool("execute", {"command": "git push --force origin main"}).effect
        == "deny"
    )
    assert engine.evaluate_tool("execute", {"command": "git status && sudo reboot"}).effect == "ask"
    assert engine.evaluate_tool("execute", {"command": "git status && rm -rf /"}).effect == "deny"


def test_shell_scanner_denies_opaque_dynamic_commands_when_deny_rules_active() -> None:
    engine = PermissionEngine.for_mode("request_review")

    for cmd in [
        "eval 'rm -rf /'",
        "echo $(whoami)",
        "echo `id`",
        "bash -c 'ls'",
    ]:
        res = engine.evaluate_tool("execute", {"command": cmd})
        assert res.effect == "deny", f"expected deny for {cmd}, got {res}"
        assert res.save_allowed is False

    parsed = scan_shell_command("FOO=1 git status && pytest -q")
    assert parsed.opaque_reason is None
    assert parsed.subcommands == ("git status", "pytest -q")


def test_shell_scanner_blocks_newline_background_and_grouping_bypasses() -> None:
    engine = PermissionEngine.for_mode("request_review")

    for cmd in [
        "ls -la\nrm -rf /",
        "ls -la & rm -rf /",
        "ls; rm -rf /",
        "ls && (rm -rf /)",
        "if true; then rm -rf /; fi",
        "rm -rf / 2>/dev/null",
    ]:
        assert engine.evaluate_tool("execute", {"command": cmd}).effect == "deny", cmd

    assert (
        engine.evaluate_tool("execute", {"command": "git status & sudo reboot"}).effect
        == "ask"
    )
    # Redirections cannot hide behind a safe prefix allow rule.
    assert (
        engine.evaluate_tool("execute", {"command": "echo hacked > /etc/passwd"}).effect
        == "ask"
    )
    # Quoted separators stay literal; line continuations are normalized.
    assert (
        engine.evaluate_tool("execute", {"command": 'echo "a; rm -rf /"'}).effect
        == "allow"
    )
    assert (
        engine.evaluate_tool("execute", {"command": "ls \\\n-la"}).effect == "allow"
    )


def test_saved_approvals_fallback_cannot_override_base_or_managed_deny() -> None:
    engine = PermissionEngine.for_mode(
        "request_review",
        saved_approvals=[
            PermissionRule("shell", "sudo *", "allow"),
            PermissionRule("shell", "rm -rf /*", "allow"),
            PermissionRule("read", "*.env", "allow"),
        ],
    )
    # Saved approval settles `ask` -> `allow`
    assert engine.evaluate_tool("execute", {"command": "sudo ls"}).effect == "allow"
    assert engine.evaluate_tool("read_file", {"file_path": "/app/.env"}).effect == "allow"
    # Saved approval NEVER overrides `deny`
    assert engine.evaluate_tool("execute", {"command": "rm -rf /"}).effect == "deny"


def test_managed_policy_forces_ask_even_in_turbo_and_blocks_wildcard_allow() -> None:
    engine = PermissionEngine.for_mode("turbo")

    # Normal actions auto-allow in turbo
    assert engine.evaluate_tool("execute", {"command": "sudo ls"}).effect == "allow"
    # Hard managed deny still blocks root wipe
    assert engine.evaluate_tool("execute", {"command": "rm -rf /"}).effect == "deny"
    # Secret-bearing config tools still force `ask` with required=True & save_allowed=False
    decision = engine.evaluate_tool("ovo_configure_model", {"api_key": "sk-secret"})
    assert decision.effect == "ask"
    assert decision.required is True
    assert decision.save_allowed is False

    # Custom managed tool_use deny wins over turbo wildcard allow
    custom = PermissionEngine(
        base_rules=[PermissionRule("*", "*", "allow")],
        managed_policies=[
            ManagedPolicyRule(kind="tool_use", action="web", resource="*evil*", effect="deny")
        ],
    )
    assert custom.evaluate_tool("web_fetch", {"url": "https://evil.example/x"}).effect == "deny"


def test_unattended_mode_fails_closed_on_ask() -> None:
    engine = PermissionEngine.for_mode("request_review", unattended=True)
    # Allowed tools still run
    assert (
        engine.evaluate_tool("read_file", {"file_path": "/workspace/README.md"}).effect == "allow"
    )
    # Anything that would ask becomes `deny` when nobody is present
    decision = engine.evaluate_tool("delete", {"file_path": "/workspace/a.py"})
    assert decision.effect == "deny"
    assert "nobody is present" in decision.reason


def test_redact_sensitive_args_masks_secrets() -> None:
    redacted = redact_sensitive_args(
        {
            "provider": "openai",
            "api_key": "sk-12345",
            "headers": {"Authorization": "Bearer secret"},
            "nested": {"bot_token": "tok-xyz", "safe": "ok"},
        }
    )
    assert redacted["provider"] == "openai"
    assert redacted["api_key"] == "***REDACTED***"
    assert redacted["headers"] == {"Authorization": "***REDACTED***"}
    assert redact_sensitive_args({"tokens": ["a", "b"]})["tokens"] == [
        "***REDACTED***",
        "***REDACTED***",
    ]
    assert redacted["nested"]["bot_token"] == "***REDACTED***"
    assert redacted["nested"]["safe"] == "ok"


def test_build_resume_command_fails_closed_on_missing_decisions() -> None:
    intr1 = SimpleNamespace(id="i1", value={"action_requests": [{"name": "a"}]})
    intr2 = SimpleNamespace(id="i2", value={"action_requests": [{"name": "b"}]})

    # Empty decisions must reject ALL pending interrupts (never auto-approve)
    cmd_empty = _build_resume_command([intr1, intr2], [])
    assert cmd_empty.resume["i1"]["decisions"][0]["type"] == "reject"
    assert cmd_empty.resume["i2"]["decisions"][0]["type"] == "reject"

    # Short decisions list must NOT replicate the last approve to unreviewed interrupts
    cmd_short = _build_resume_command([intr1, intr2], [{"type": "approve"}])
    assert cmd_short.resume["i1"]["decisions"][0]["type"] == "approve"
    assert cmd_short.resume["i2"]["decisions"][0]["type"] == "reject"
