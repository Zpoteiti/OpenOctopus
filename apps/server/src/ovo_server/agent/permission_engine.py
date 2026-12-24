"""OpenCode-inspired 4-layer permission & HITL engine for OpenOctopus.

Models permission evaluation after OpenCode V2 (``packages/core/src/permission``
+ ``managed-policy.ts`` + ``shell/permissions.ts``):

1. **Effect lattice**: ``deny > ask > allow``. When a single tool call touches
   multiple resources (e.g. a chained shell command split into subcommands),
   the strictest effect wins. Unmatched requests default to ``ask`` (fail-closed).
2. **4-layer precedence**:
   - **Base** (ordered last-match-wins: mode defaults -> team/user rules -> session rules).
     If Base resolves to ``deny``, nothing downstream can override it.
   - **ManagedPolicy** (admin/system guardrails):
     - ``tool_use: deny`` -> hard deny (cannot be overridden).
     - ``require_ask`` -> downgrades ``allow`` to ``ask`` with ``required=True``
       (e.g. secret-bearing config tools even in ``turbo`` mode).
     - ``no_save`` -> blocks saving/replaying "always allow" rules.
   - **SavedApprovals** (``fallback`` semantics): ONLY settles ``ask`` -> ``allow``.
     Never overrides ``deny`` or ``allow`` from Base or ManagedPolicy.
   - **Unattended** (cron / webhook / headless runs): any remaining ``ask`` that is
     not explicitly allowed by unattended rules is converted to ``deny`` (fail-closed).
3. **Shell static scanner**: splits chained/piped commands (``&&``, ``||``, ``;``,
   ``|``) and evaluates every subcommand individually. Opaque dynamic commands
   (``eval``, backticks, ``$(...)``, ``sh -c``/``bash -c``) are **hard-denied**
   whenever any ``shell`` deny rule is active, preventing blacklist bypasses.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from langchain.agents.middleware.types import AgentMiddleware, ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command, interrupt

PermissionEffect = Literal["allow", "ask", "deny"]

#: Actions that are NEVER granted by a wildcard ``*`` allow rule (must be named explicitly).
EXPLICIT_ONLY_ACTIONS: frozenset[str] = frozenset(
    {
        "ovo_configure_model",
        "ovo_configure_mcp",
        "ovo_configure_channel",
        "ovo_share_device",
        "ovo_share_workspace",
    }
)

_SECRET_ARG_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "bot_token",
        "secret",
        "signing_secret",
        "client_secret",
        "password",
        "authorization",
        "bearer",
        "headers",
        "credentials",
        "aes_key",
        "encoding_aes_key",
    }
)

_OPAQUE_SHELL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("eval", re.compile(r"(?:^|[;&|(\s])eval(?:\s|$)")),
    ("command substitution $(...)", re.compile(r"\$\(")),
    ("backtick substitution", re.compile(r"`")),
    ("nested shell -c", re.compile(r"(?:^|[;&|\s])(?:ba|z|da|k)?sh\s+-[a-zA-Z]*c\b")),
)

#: Leading shell syntax keywords stripped before matching a subcommand.
_SHELL_PREFIX_KEYWORDS = frozenset(
    {
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "for",
        "in",
        "do",
        "done",
        "while",
        "until",
        "case",
        "esac",
        "time",
        "!",
        "{",
        "}",
        "(",
        ")",
    }
)


@dataclass(frozen=True)
class PermissionRule:
    """Single ordered rule matching ``(action, resource)`` with glob wildcards."""

    action: str
    resource: str
    effect: PermissionEffect
    reason: str = ""


@dataclass(frozen=True)
class ManagedPolicyRule:
    """Admin/system guardrail rule evaluated after Base."""

    kind: Literal["tool_use", "require_ask", "no_save"]
    action: str
    resource: str
    effect: Literal["allow", "deny"] = "deny"
    message: str = "Blocked by security policy"


@dataclass(frozen=True)
class PermissionDecision:
    """Result of evaluating a tool call through the 4-layer engine."""

    effect: PermissionEffect
    action: str
    resources: tuple[str, ...]
    reason: str = ""
    required: bool = False
    save_allowed: bool = True


@dataclass(frozen=True)
class ShellScanResult:
    """Parsed subcommands or opaque failure reason from a shell command."""

    subcommands: tuple[str, ...] = ()
    opaque_reason: str | None = None


def _is_universal_pattern(pattern: str) -> bool:
    return bool(re.fullmatch(r"\*+(?: \*)?", pattern))


def _wildcard_match(value: str, pattern: str, *, ignore_case: bool = False) -> bool:
    """OpenCode-compatible glob matching (trailing `` *`` also matches bare command)."""
    if ignore_case:
        value = value.lower()
        pattern = pattern.lower()
    if pattern.endswith(" *"):
        prefix = pattern[:-2]
        if value == prefix or fnmatch.fnmatchcase(value, prefix):
            return True
    return fnmatch.fnmatchcase(value, pattern)


def _matches_action(rule: PermissionRule, action: str) -> bool:
    if (
        rule.effect == "allow"
        and rule.action != action
        and action in EXPLICIT_ONLY_ACTIONS
    ):
        return False
    return _wildcard_match(action, rule.action)


def _normalize_resource_path(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    if cleaned.startswith("/"):
        # POSIX normpath preserves a leading double slash; collapse it so
        # `//etc/passwd` cannot bypass the `/etc/*` policy pattern.
        cleaned = "/" + cleaned.lstrip("/")
    return posixpath.normpath(cleaned)


def _split_shell_segments(command: str) -> tuple[list[str], bool, str | None]:
    """Quote-aware split on unquoted shell command separators.

    Returns ``(segments, has_redirection, opaque_reason)``. Quoted separators
    stay inside one segment, while unquoted newlines, ``;``, ``&``, ``&&``,
    ``||`` and ``|`` split subcommands. Redirections are flagged separately
    so prefix allow rules (e.g. ``echo *``) cannot silently write/read files.
    """
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    has_redirection = False
    i = 0
    length = len(command)

    def flush() -> None:
        nonlocal buf
        segment = "".join(buf).strip()
        if segment:
            segments.append(segment)
        buf = []

    while i < length:
        ch = command[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            buf.append(ch)
            if ch == "\\" and i + 1 < length:
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue

        # Unquoted context.
        if ch == "\\":
            if i + 1 < length and command[i + 1] == "\n":
                i += 2  # line continuation
                continue
            if (
                i + 2 < length
                and command[i + 1] == "\r"
                and command[i + 2] == "\n"
            ):
                i += 3
                continue
            buf.append(ch)
            if i + 1 < length:
                buf.append(command[i + 1])
                i += 2
            else:
                i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in "<>" or (ch == "&" and i + 1 < length and command[i + 1] == ">"):
            has_redirection = True
            buf.append(ch)
            i += 1
            # Consume the rest of an operator like >>, <<, >&, &>, >|.
            while i < length and command[i] in "<>&|":
                buf.append(command[i])
                i += 1
            continue
        if ch in "\n;|&":
            if ch in "|&" and i + 1 < length and command[i + 1] == ch:
                i += 2
            else:
                i += 1
            flush()
            continue
        buf.append(ch)
        i += 1

    if quote is not None:
        return [], False, "unbalanced shell quotes"
    flush()
    return segments, has_redirection, None


def _strip_grouping(segment: str) -> str:
    seg = segment.strip()
    changed = True
    while changed:
        changed = False
        if seg.startswith(("(", "{")):
            seg = seg[1:].strip()
            changed = True
        if seg.endswith((")", "}")):
            seg = seg[:-1].strip()
            changed = True
    return seg


def scan_shell_command(command: str) -> ShellScanResult:
    """Split a shell command into subcommands or flag opaque dynamic execution."""
    stripped = (command or "").strip()
    if not stripped:
        return ShellScanResult(subcommands=("",))

    for label, pattern in _OPAQUE_SHELL_PATTERNS:
        if pattern.search(stripped):
            return ShellScanResult(opaque_reason=f"dynamic shell construct ({label})")

    # Reject unquoted process substitution / multiline scripts with control flow
    if "<(" in stripped or ">(" in stripped:
        return ShellScanResult(opaque_reason="process substitution")

    raw_segments, has_redirection, reason = _split_shell_segments(stripped)
    if reason is not None:
        return ShellScanResult(opaque_reason=reason)

    normalized: list[str] = []
    for raw_segment in raw_segments:
        segment = _strip_grouping(raw_segment)
        if not segment:
            continue
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            return ShellScanResult(opaque_reason="unbalanced shell quotes")
        if not tokens:
            continue
        # Strip leading env var assignments like FOO=bar cmd ...
        idx = 0
        while idx < len(tokens) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[idx]):
            idx += 1
        cmd_tokens = tokens[idx:] if idx < len(tokens) else tokens
        # Strip leading shell syntax keywords (`then rm ...`, `do rm ...`).
        while cmd_tokens and cmd_tokens[0] in _SHELL_PREFIX_KEYWORDS:
            cmd_tokens = cmd_tokens[1:]
        if not cmd_tokens:
            continue
        normalized.append(" ".join(cmd_tokens))

    if has_redirection:
        # A synthetic resource that matches no shell allow-prefix: forces ask
        # unless a stricter deny matched another subcommand.
        normalized.append("<redirection>")

    if not normalized:
        return ShellScanResult(subcommands=(stripped,))
    return ShellScanResult(subcommands=tuple(normalized))


def _match_last(
    rules: Sequence[PermissionRule],
    action: str,
    resource: str,
    *,
    ignore_case: bool = False,
) -> PermissionRule | None:
    for rule in reversed(rules):
        if _matches_action(rule, action) and _wildcard_match(
            resource, rule.resource, ignore_case=ignore_case
        ):
            return rule
    return None


def has_deny_rule(rules: Sequence[PermissionRule], action: str) -> bool:
    """Sound check for whether any resource of ``action`` can resolve to ``deny``."""
    reachable: set[PermissionEffect] = {"ask"}
    for rule in rules:
        if not _matches_action(rule, action):
            continue
        if _is_universal_pattern(rule.resource):
            reachable.clear()
            reachable.add(rule.effect)
        else:
            reachable.add(rule.effect)
    return "deny" in reachable


def default_rules_for_mode(permission_mode: str) -> list[PermissionRule]:
    """Build OpenCode-style base ruleset for ``read_only`` / ``request_review`` / ``turbo``."""
    if permission_mode == "read_only":
        return [
            PermissionRule("*", "*", "ask", "Read-only mode requires approval for mutations"),
            PermissionRule("read", "*", "allow"),
            PermissionRule("read", "*.env", "ask", "Reading .env requires approval"),
            PermissionRule("read", "*.env.*", "ask", "Reading .env.* requires approval"),
            PermissionRule("read", "*.env.example", "allow"),
            PermissionRule("read", "*.env.sample", "allow"),
            PermissionRule("list", "*", "allow"),
            PermissionRule("glob", "*", "allow"),
            PermissionRule("grep", "*", "allow"),
            PermissionRule("web", "*", "allow"),
            PermissionRule("memory_read", "*", "allow"),
            PermissionRule("device_mcp_list", "*", "allow"),
            PermissionRule("tool_search", "*", "allow"),
        ]

    if permission_mode == "turbo":
        return [
            PermissionRule("*", "*", "allow"),
            # Even in turbo, guard obvious catastrophic shell patterns unless overridden.
            PermissionRule("shell", "rm -rf /*", "deny", "Refusing destructive root rm -rf"),
            PermissionRule("shell", "mkfs*", "deny", "Refusing filesystem format command"),
            PermissionRule("shell", "dd if=*", "ask", "Raw disk write requires approval"),
        ]

    # Default: request_review — OpenCode "Build" ergonomics:
    # - Normal file reads & edits/writes proceed without annoying HITL popups!
    # - Sensitive secret files (.env, SSH keys, system paths) require approval.
    # - Safe read-only/dev shell commands auto-allow; destructive commands deny or ask.
    # - External/irreversible mutations (delete, device_mcp_call, GUI input, self-mgmt) ask.
    return [
        # Default allow for everyday reads & edits/writes (fixes "every file write prompts" UX)
        PermissionRule("*", "*", "allow"),
        # Secret & system file protection (OpenCode default)
        PermissionRule("read", "*.env", "ask", "Reading .env secrets requires approval"),
        PermissionRule("read", "*.env.*", "ask", "Reading .env.* secrets requires approval"),
        PermissionRule("read", "*.env.example", "allow"),
        PermissionRule("read", "*.env.sample", "allow"),
        PermissionRule("read", "*.ssh/*", "ask", "Reading SSH keys requires approval"),
        PermissionRule("edit", "*.env", "ask", "Editing .env secrets requires approval"),
        PermissionRule("edit", "*.env.*", "ask", "Editing .env.* secrets requires approval"),
        PermissionRule("edit", "*.env.example", "allow"),
        PermissionRule("edit", "*.ssh/*", "ask", "Editing SSH keys requires approval"),
        PermissionRule("edit", "/etc/*", "ask", "Editing system /etc files requires approval"),
        # File deletion always asks
        PermissionRule("delete", "*", "ask", "Deleting files requires approval"),
        # Shell: ask by default, auto-allow safe/dev commands, deny catastrophic ones
        PermissionRule("shell", "*", "ask", "Shell command requires approval"),
        PermissionRule("shell", "ls *", "allow"),
        PermissionRule("shell", "pwd *", "allow"),
        PermissionRule("shell", "cat *", "allow"),
        PermissionRule("shell", "head *", "allow"),
        PermissionRule("shell", "tail *", "allow"),
        PermissionRule("shell", "wc *", "allow"),
        PermissionRule("shell", "find *", "allow"),
        PermissionRule("shell", "rg *", "allow"),
        PermissionRule("shell", "grep *", "allow"),
        PermissionRule("shell", "echo *", "allow"),
        PermissionRule("shell", "which *", "allow"),
        PermissionRule("shell", "env", "allow"),
        PermissionRule("shell", "git status *", "allow"),
        PermissionRule("shell", "git diff *", "allow"),
        PermissionRule("shell", "git log *", "allow"),
        PermissionRule("shell", "git branch *", "allow"),
        PermissionRule("shell", "git show *", "allow"),
        PermissionRule("shell", "pytest *", "allow"),
        PermissionRule("shell", "uv run *", "allow"),
        PermissionRule("shell", "npm test *", "allow"),
        PermissionRule("shell", "npm run lint *", "allow"),
        PermissionRule("shell", "npm run typecheck *", "allow"),
        PermissionRule("shell", "npm run build *", "allow"),
        PermissionRule("shell", "pnpm test *", "allow"),
        PermissionRule("shell", "python3 *", "allow"),
        PermissionRule("shell", "python *", "allow"),
        PermissionRule("shell", "node *", "allow"),
        # Dangerous shell commands: ask or hard-deny
        PermissionRule("shell", "rm -rf /*", "deny", "Refusing destructive root rm -rf"),
        PermissionRule("shell", "rm -rf ~*", "deny", "Refusing destructive home rm -rf"),
        PermissionRule("shell", "mkfs*", "deny", "Refusing filesystem format command"),
        PermissionRule("shell", "sudo *", "ask", "Privileged sudo command requires approval"),
        PermissionRule("shell", "rm *", "ask", "File removal command requires approval"),
        PermissionRule("shell", "git push --force*", "deny", "Force push blocked by policy"),
        PermissionRule("shell", "git push -f *", "deny", "Force push blocked by policy"),
        PermissionRule("shell", "git reset --hard*", "ask", "Hard git reset requires approval"),
        # Device & self-management high-impact actions
        PermissionRule("device_browser_action", "*", "ask", "Browser action requires approval"),
        PermissionRule("device_mcp_call", "*", "ask", "Device MCP tool call requires approval"),
        PermissionRule("device_input", "*", "ask", "Desktop GUI input requires approval"),
        PermissionRule("ovo_manage", "*", "ask", "Account/workspace management requires approval"),
    ]


def default_managed_policies() -> list[ManagedPolicyRule]:
    """System-wide hard policies (cannot be bypassed by saved approvals or turbo)."""
    return [
        # Hard-deny catastrophic root wipe even in turbo mode
        ManagedPolicyRule(
            kind="tool_use",
            action="shell",
            resource="rm -rf /",
            effect="deny",
            message="Blocked by security policy: destructive root rm -rf",
        ),
        ManagedPolicyRule(
            kind="tool_use",
            action="shell",
            resource="rm -rf /*",
            effect="deny",
            message="Blocked by security policy: destructive root rm -rf",
        ),
        # Secret-bearing self-management tools ALWAYS require explicit approval (even in turbo)
        ManagedPolicyRule(
            kind="require_ask",
            action="ovo_configure_model",
            resource="*",
            effect="deny",
            message="Model credential configuration always requires approval",
        ),
        ManagedPolicyRule(
            kind="no_save",
            action="ovo_configure_model",
            resource="*",
            effect="deny",
        ),
        ManagedPolicyRule(
            kind="require_ask",
            action="ovo_configure_mcp",
            resource="bearer*",
            effect="deny",
            message="Bearer-authenticated MCP configuration requires approval",
        ),
        ManagedPolicyRule(
            kind="require_ask",
            action="ovo_configure_channel",
            resource="*",
            effect="deny",
            message="Channel credential configuration requires approval",
        ),
    ]


def redact_sensitive_args(args: Any) -> Any:
    """Recursively redact secret-looking fields before emitting/checkpointing HITL payloads."""
    if isinstance(args, dict):
        redacted: dict[str, Any] = {}
        for k, v in args.items():
            key_lower = str(k).lower()
            if key_lower in _SECRET_ARG_KEYS or any(
                marker in key_lower for marker in ("secret", "password", "token", "api_key")
            ):
                if isinstance(v, str) and v:
                    redacted[k] = "***REDACTED***"
                elif isinstance(v, dict) and v:
                    redacted[k] = dict.fromkeys(v, "***REDACTED***")
                elif isinstance(v, list) and v:
                    redacted[k] = ["***REDACTED***" for _ in v]
                else:
                    redacted[k] = v
            else:
                redacted[k] = redact_sensitive_args(v)
        return redacted
    if isinstance(args, list):
        return [redact_sensitive_args(item) for item in args]
    return args


def _tool_to_action_and_resources(
    tool_name: str, args: dict[str, Any]
) -> tuple[str, list[str], str | None]:
    """Map an OpenOctopus tool invocation to ``(action, resources, opaque_reason)``."""
    if tool_name == "read_file":
        raw_path = str(args.get("file_path") or args.get("path") or "")
        return "read", [_normalize_resource_path(raw_path) or "*"], None
    if tool_name in {"write_file", "edit_file"}:
        raw_path = str(args.get("file_path") or args.get("path") or "")
        return "edit", [_normalize_resource_path(raw_path) or "*"], None
    if tool_name == "delete":
        raw_path = str(args.get("file_path") or args.get("path") or "")
        return "delete", [_normalize_resource_path(raw_path) or "*"], None
    if tool_name in {"ls", "list_files"}:
        return "list", [_normalize_resource_path(str(args.get("path") or "")) or "*"], None
    if tool_name == "glob":
        return "glob", [str(args.get("pattern") or "*")], None
    if tool_name == "grep":
        return "grep", [str(args.get("pattern") or "*")], None
    if tool_name == "execute":
        cmd = str(args.get("command") or "")
        scanned = scan_shell_command(cmd)
        if scanned.opaque_reason is not None:
            return "shell", [cmd or "*"], scanned.opaque_reason
        return "shell", list(scanned.subcommands), None
    if tool_name in {
        "device_input_click",
        "device_input_scroll",
        "device_input_type",
        "device_input_hotkey",
        "device_fast_action",
    }:
        return "device_input", [tool_name], None
    if tool_name == "ovo_configure_mcp":
        auth_mode = str(args.get("auth_mode") or "none").strip().lower()
        return "ovo_configure_mcp", [auth_mode], None
    if tool_name == "ovo_configure_channel":
        kind = str(args.get("kind") or "*").strip().lower()
        return "ovo_configure_channel", [kind], None
    if tool_name in {
        "ovo_share_device",
        "ovo_share_workspace",
        "ovo_join_org",
        "ovo_manage_mcp",
        "ovo_manage_channel",
        "ovo_create_skill_draft",
    }:
        return "ovo_manage", [tool_name], None
    if tool_name in {"web_search", "web_fetch", "device_web_fetch"}:
        return "web", [str(args.get("url") or args.get("query") or "*")], None
    if tool_name in {"memory_search", "memory_get"}:
        return "memory_read", [tool_name], None
    return tool_name, ["*"], None


@dataclass
class PermissionEngine:
    """OpenCode-style 4-layer permission evaluator."""

    base_rules: list[PermissionRule] = field(default_factory=list)
    managed_policies: list[ManagedPolicyRule] = field(default_factory=default_managed_policies)
    saved_approvals: list[PermissionRule] = field(default_factory=list)
    unattended_rules: list[PermissionRule] | None = None

    @classmethod
    def for_mode(
        cls,
        permission_mode: str,
        *,
        extra_rules: Sequence[PermissionRule] = (),
        saved_approvals: Sequence[PermissionRule] = (),
        unattended: bool = False,
        unattended_rules: Sequence[PermissionRule] = (),
    ) -> PermissionEngine:
        rules = [*default_rules_for_mode(permission_mode), *extra_rules]
        return cls(
            base_rules=rules,
            managed_policies=default_managed_policies(),
            saved_approvals=list(saved_approvals),
            unattended_rules=list(unattended_rules) if unattended else None,
        )

    def _match_managed(
        self,
        kind: Literal["tool_use", "require_ask", "no_save"],
        action: str,
        resource: str,
        *,
        ignore_case: bool = False,
    ) -> ManagedPolicyRule | None:
        for policy in reversed(self.managed_policies):
            if policy.kind != kind:
                continue
            if _wildcard_match(action, policy.action) and _wildcard_match(
                resource, policy.resource, ignore_case=ignore_case
            ):
                return policy
        return None

    def evaluate_tool(self, tool_name: str, args: Any) -> PermissionDecision:
        """Evaluate a tool call through all 4 layers (Base -> Managed -> Saved -> Unattended)."""
        safe_args = args if isinstance(args, dict) else {}
        action, resources, opaque_reason = _tool_to_action_and_resources(tool_name, safe_args)
        ignore_case = action in {"read", "edit", "delete"}

        # Opaque shell command protection (OpenCode shell/permissions.ts:34-43):
        # If any shell deny rule exists, refuse dynamic/unverifiable commands outright.
        if action == "shell" and opaque_reason is not None:
            has_shell_deny = has_deny_rule(self.base_rules, "shell") or any(
                p.kind == "tool_use"
                and p.effect == "deny"
                and (p.action in {"*", "shell"})
                for p in self.managed_policies
            )
            if has_shell_deny:
                return PermissionDecision(
                    effect="deny",
                    action=action,
                    resources=tuple(resources),
                    reason=(
                        f"Shell scanner cannot verify command ({opaque_reason}) while shell "
                        "deny rules are active; rewrite without dynamic execution."
                    ),
                    save_allowed=False,
                )
            # Even without deny rules, opaque shell must ask and cannot be saved.
            if self.unattended_rules is not None:
                return PermissionDecision(
                    effect="deny",
                    action=action,
                    resources=tuple(resources),
                    reason=(
                        f"Opaque shell command ({opaque_reason}) requires approval, "
                        "and nobody is present to give it."
                    ),
                    save_allowed=False,
                )
            return PermissionDecision(
                effect="ask",
                action=action,
                resources=tuple(resources),
                reason=f"Shell command contains dynamic execution ({opaque_reason}).",
                required=True,
                save_allowed=False,
            )

        # Layer 1: Base (ordered last-match-wins, default ask; lattice deny > ask > allow)
        base_effects: list[PermissionEffect] = []
        base_reasons: list[str] = []
        for res in resources:
            matched = _match_last(self.base_rules, action, res, ignore_case=ignore_case)
            if matched is None:
                base_effects.append("ask")
            else:
                base_effects.append(matched.effect)
                if matched.reason:
                    base_reasons.append(matched.reason)

        if "deny" in base_effects:
            return PermissionDecision(
                effect="deny",
                action=action,
                resources=tuple(resources),
                reason=base_reasons[0] if base_reasons else f"Permission denied: {action}",
                save_allowed=False,
            )

        # Layer 2: ManagedPolicy (tool_use deny outranks everything; require_ask forces HITL)
        for res in resources:
            denied = self._match_managed("tool_use", action, res, ignore_case=ignore_case)
            if denied is not None and denied.effect == "deny":
                return PermissionDecision(
                    effect="deny",
                    action=action,
                    resources=tuple(resources),
                    reason=denied.message,
                    save_allowed=False,
                )

        save_denied = any(
            (p := self._match_managed("no_save", action, res, ignore_case=ignore_case)) is not None
            and p.effect == "deny"
            for res in resources
        )
        require_ask_policy = next(
            (
                p
                for res in resources
                if (p := self._match_managed("require_ask", action, res, ignore_case=ignore_case))
                is not None
                and p.effect == "deny"
            ),
            None,
        )
        if require_ask_policy is not None:
            if self.unattended_rules is not None:
                return PermissionDecision(
                    effect="deny",
                    action=action,
                    resources=tuple(resources),
                    reason=(
                        f"Permission {action} requires explicit approval, "
                        "and nobody is present to give it."
                    ),
                    required=True,
                    save_allowed=False,
                )
            return PermissionDecision(
                effect="ask",
                action=action,
                resources=tuple(resources),
                reason=require_ask_policy.message,
                required=True,
                save_allowed=not save_denied,
            )

        # Layer 3: SavedApprovals (fallback semantics: ONLY settles `ask`, never overrides `deny`)
        effective_effects: list[PermissionEffect] = []
        for res, base_eff in zip(resources, base_effects, strict=True):
            if base_eff != "ask" or save_denied:
                effective_effects.append(base_eff)
                continue
            saved_match = _match_last(
                self.saved_approvals, action, res, ignore_case=ignore_case
            )
            if saved_match is not None and saved_match.effect == "allow":
                effective_effects.append("allow")
            else:
                effective_effects.append("ask")

        final_effect: PermissionEffect = (
            "deny"
            if "deny" in effective_effects
            else ("ask" if "ask" in effective_effects else "allow")
        )

        # Layer 4: Unattended (fail-closed when nobody is present to answer an `ask`)
        if final_effect == "ask" and self.unattended_rules is not None:
            all_allowed = all(
                (m := _match_last(self.unattended_rules, action, res, ignore_case=ignore_case))
                is not None
                and m.effect == "allow"
                for res in resources
            )
            if all_allowed and resources:
                return PermissionDecision(
                    effect="allow",
                    action=action,
                    resources=tuple(resources),
                    save_allowed=False,
                )
            return PermissionDecision(
                effect="deny",
                action=action,
                resources=tuple(resources),
                reason=f"Permission {action} needs approval, and nobody is present to give it.",
                save_allowed=False,
            )

        return PermissionDecision(
            effect=final_effect,
            action=action,
            resources=tuple(resources),
            reason=base_reasons[0] if base_reasons else "",
            save_allowed=not save_denied,
        )


class PermissionMiddleware(AgentMiddleware[Any, Any, Any]):
    """Unified HITL & policy middleware backed by :class:`PermissionEngine`.

    Replaces the separate ``RequestReviewPathGuardMiddleware`` and
    ``SecretInputHitlMiddleware`` with one OpenCode-aligned 4-layer gate:
    - ``allow``: runs immediately without prompting.
    - ``deny``: blocks immediately and returns a refusal ``ToolMessage``.
    - ``ask``: emits a secret-redacted HITL interrupt and fails closed on
      missing/malformed decisions or invalid ``edit`` payloads.
    """

    def __init__(
        self,
        engine: PermissionEngine,
        *,
        allowed_decisions: Sequence[str] = ("approve", "edit", "reject", "respond"),
    ) -> None:
        self._engine = engine
        self._allowed_decisions = list(allowed_decisions)

    def _evaluate_and_gate(
        self, request: ToolCallRequest
    ) -> tuple[ToolCallRequest, ToolMessage | None]:
        tool_name = str(request.tool_call.get("name") or "")
        raw_args = request.tool_call.get("args") or {}
        tc_id = str(request.tool_call.get("id") or "")

        decision = self._engine.evaluate_tool(tool_name, raw_args)
        if decision.effect == "allow":
            return request, None
        if decision.effect == "deny":
            reason = decision.reason or f"Permission denied for {tool_name}."
            return request, ToolMessage(
                content=f"Permission denied: {reason}",
                tool_call_id=tc_id,
                name=tool_name,
            )

        # Effect == "ask": redact any secret arguments before checkpointing/broadcasting.
        safe_args = redact_sensitive_args(dict(raw_args) if isinstance(raw_args, dict) else {})
        resource_preview = ", ".join(decision.resources[:3])
        if len(decision.resources) > 3:
            resource_preview += f" (+{len(decision.resources) - 3} more)"
        desc_lines = [
            decision.reason or f"Tool execution requires approval ({decision.action})",
            f"Tool: {tool_name}",
        ]
        if resource_preview and resource_preview != "*":
            desc_lines.append(f"Target: {resource_preview}")

        payload = {
            "action_requests": [
                {
                    "name": tool_name,
                    "args": safe_args,
                    "description": "\n".join(desc_lines),
                    "required": decision.required,
                    "save_allowed": decision.save_allowed,
                }
            ],
            "review_configs": [
                {
                    "action_name": tool_name,
                    "allowed_decisions": list(self._allowed_decisions),
                }
            ],
        }
        resume = interrupt(payload)
        decisions = resume.get("decisions") if isinstance(resume, dict) else None
        first = decisions[0] if isinstance(decisions, list) and decisions else None
        dtype = str(first.get("type") or "reject") if isinstance(first, dict) else "reject"

        if dtype == "approve":
            # Support optional "always" save flag when allowed by policy
            if (
                isinstance(first, dict)
                and first.get("always") is True
                and decision.save_allowed
            ):
                for res in decision.resources:
                    self._engine.saved_approvals.append(
                        PermissionRule(decision.action, res, "allow")
                    )
            return request, None

        if dtype == "edit":
            edited = first.get("edited_action") if isinstance(first, dict) else None
            if isinstance(edited, dict) and isinstance(edited.get("args"), dict):
                updated_call = {**request.tool_call, "args": edited["args"]}
                return request.override(tool_call=cast(Any, updated_call)), None
            # Fail closed: never silently execute unedited call when edit payload is invalid.
            return request, ToolMessage(
                content=f"Rejected {tool_name}: invalid edit payload.",
                tool_call_id=tc_id,
                name=tool_name,
            )

        note = str(first.get("message") or "").strip() if isinstance(first, dict) else ""
        if note:
            msg = f"User rejected {tool_name} with feedback: {note}"
        else:
            msg = f"User rejected {tool_name}. Stop and wait for instructions."
        return request, ToolMessage(content=msg, tool_call_id=tc_id, name=tool_name)

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        next_req, blocked = self._evaluate_and_gate(request)
        if blocked is not None:
            return blocked
        return handler(next_req)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        next_req, blocked = self._evaluate_and_gate(request)
        if blocked is not None:
            return blocked
        return await handler(next_req)
