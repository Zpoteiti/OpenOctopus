"""Shared channel control command engine (Layer 1 text + Layer 2 native UI).

All commands are strictly scoped to ``(session_id, user_id)`` via ``SessionMember``:
- Web / DM sessions behave as per-session memory.
- Group chats isolate each invoker's model/billing and ``permission_mode``.
- Zero tokens spent, never persisted to chat history.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.db import Database
from ovo_server.models import (
    MemberRole,
    ModelConnection,
    OrgGroup,
    OrgGroupMember,
    SessionMember,
    Team,
    TeamRole,
    User,
)
from ovo_server.services.model_catalog import get_model_catalog
from ovo_server.services.team_service import get_membership

PENDING_MENU_TTL_SECONDS = 120.0
MAX_DISCORD_OPTIONS = 25
MAX_TEXT_MENU_OPTIONS = 10

_VALID_PERM_MODES = ("read_only", "request_review", "turbo")
_PERM_ALIASES: dict[str, str] = {
    "read_only": "read_only",
    "readonly": "read_only",
    "ro": "read_only",
    "只读": "read_only",
    "request_review": "request_review",
    "review": "request_review",
    "ask": "request_review",
    "审批": "request_review",
    "turbo": "turbo",
    "auto": "turbo",
    "极速": "turbo",
}
_PERM_LABELS: dict[str, str] = {
    "read_only": "Read-only (只读)",
    "request_review": "Ask before risky (敏感操作审批)",
    "turbo": "Turbo (全自动)",
}
_DEFAULT_EFFORT_LEVELS = ("off", "low", "medium", "high", "xhigh", "max")

_CMD_RE = re.compile(
    r"^/(help|status|models?|effort|think|perm|permissions)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$",
    re.IGNORECASE,
)
_NUMERIC_PICK_RE = re.compile(r"^(\d{1,2})(?:\s+([a-zA-Z]+))?$")


@dataclass(frozen=True)
class ParsedCommand:
    name: str  # help | status | models | effort | perm
    args: str


@dataclass(frozen=True)
class ModelCandidate:
    connection_id: str
    connection_name: str
    provider: str
    model_name: str
    scope: str  # personal | org
    favorite: bool
    is_last: bool
    efforts: tuple[str, ...]

    @property
    def encoded(self) -> str:
        return f"{self.connection_id}::{self.model_name}"

    @property
    def short_label(self) -> str:
        prefix = "⭐ " if self.favorite else ""
        return f"{prefix}{self.model_name} ({self.connection_name})"


@dataclass(frozen=True)
class CommandResult:
    reply: str
    telegram_markup: dict[str, Any] | None = None
    discord_components: list[dict[str, Any]] | None = None
    callback_toast: str | None = None


def parse_channel_command(text: str) -> ParsedCommand | None:
    """Strictly parse a single-line control command (never strips mid-sentence prose)."""
    raw = (text or "").strip()
    if not raw or "\n" in raw or "\r" in raw or len(raw) > 80:
        return None
    match = _CMD_RE.match(raw)
    if not match:
        return None
    cmd = match.group(1).lower()
    args = (match.group(2) or "").strip()
    if cmd in ("model", "models"):
        return ParsedCommand(name="models", args=args)
    if cmd in ("effort", "think"):
        return ParsedCommand(name="effort", args=args)
    if cmd in ("perm", "permissions"):
        return ParsedCommand(name="perm", args=args)
    return ParsedCommand(name=cmd, args=args)


async def ensure_session_member(
    db: AsyncSession, *, session_id: uuid.UUID, user_id: uuid.UUID
) -> SessionMember:
    row = await db.get(SessionMember, (session_id, user_id))
    if row is None:
        row = SessionMember(
            session_id=session_id,
            user_id=user_id,
            role=MemberRole.EDITOR,
        )
        db.add(row)
        await db.flush()
    return row


def _efforts_for_connection(conn: ModelConnection, model_name: str) -> tuple[str, ...]:
    if isinstance(conn.reasoning_effort_levels, list) and conn.reasoning_effort_levels:
        return tuple(str(x) for x in conn.reasoning_effort_levels if str(x).strip())
    spec = get_model_catalog().lookup_model(conn.provider, model_name)
    if spec is not None and spec.reasoning_effort_levels:
        return tuple(spec.reasoning_effort_levels)
    if spec is not None and spec.reasoning_output:
        return ("low", "medium", "high")
    if conn.supports_reasoning:
        return ("low", "medium", "high")
    return ()


async def list_callable_models_for_user(
    db: AsyncSession,
    *,
    team_id: uuid.UUID,
    user: User,
) -> list[ModelCandidate]:
    """List personal BYOK + permitted org-shared models, favorites and last-used first."""
    fav_set = {
        str(x).strip()
        for x in (user.favorite_models if isinstance(user.favorite_models, list) else [])
        if str(x).strip()
    }
    last_key = (
        f"{user.last_model_connection_id}::{user.last_model_name}"
        if user.last_model_connection_id and user.last_model_name
        else ""
    )

    conns: list[tuple[ModelConnection, str]] = []
    personal_rows = (
        await db.execute(
            select(ModelConnection)
            .where(
                ModelConnection.owner_type == "user",
                ModelConnection.owner_id == user.id,
                ModelConnection.enabled.is_(True),
            )
            .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
        )
    ).scalars().all()
    for conn in personal_rows:
        conns.append((conn, "personal"))

    team = await db.get(Team, team_id)
    if team is not None and not team.is_personal:
        membership = await get_membership(db, team_id=team_id, user_id=user.id)
        if membership is not None:
            org_rows = (
                await db.execute(
                    select(ModelConnection)
                    .where(
                        ModelConnection.owner_type == "org",
                        ModelConnection.owner_id == team_id,
                        ModelConnection.enabled.is_(True),
                    )
                    .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
                )
            ).scalars().all()
            if membership.role in (TeamRole.ADMIN, TeamRole.OWNER):
                allowed_org_rows = list(org_rows)
            else:
                group_rows = (
                    await db.execute(
                        select(OrgGroup)
                        .join(OrgGroupMember, OrgGroupMember.group_id == OrgGroup.id)
                        .where(OrgGroupMember.user_id == user.id, OrgGroup.team_id == team_id)
                    )
                ).scalars().all()
                if not group_rows or any(
                    g.allowed_model_connection_ids is None for g in group_rows
                ):
                    allowed_org_rows = list(org_rows)
                else:
                    union = {
                        str(item)
                        for g in group_rows
                        for item in (g.allowed_model_connection_ids or [])
                    }
                    allowed_org_rows = [c for c in org_rows if str(c.id) in union]
            for conn in allowed_org_rows:
                conns.append((conn, "org"))

    catalog = get_model_catalog()
    candidates: list[ModelCandidate] = []
    seen: set[str] = set()
    for conn, scope in conns:
        is_custom = conn.provider in ("openai_compatible", "custom")
        model_ids: list[str] = []
        if is_custom:
            if conn.default_model:
                model_ids = [conn.default_model]
        else:
            allowed = set(conn.allowed_models) if conn.allowed_models else None
            spec_models = [m.id for m in catalog.list_models(conn.provider)]
            if allowed:
                model_ids = [mid for mid in spec_models if mid in allowed]
                for mid in sorted(allowed):
                    if mid not in model_ids:
                        model_ids.append(mid)
            elif spec_models:
                model_ids = spec_models
            if conn.default_model and conn.default_model not in model_ids:
                model_ids.insert(0, conn.default_model)

        for model_name in model_ids:
            if not model_name:
                continue
            key = f"{conn.id}::{model_name}"
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                ModelCandidate(
                    connection_id=str(conn.id),
                    connection_name=conn.name,
                    provider=conn.provider,
                    model_name=model_name,
                    scope=scope,
                    favorite=key in fav_set,
                    is_last=(key == last_key),
                    efforts=_efforts_for_connection(conn, model_name),
                )
            )

    candidates.sort(
        key=lambda c: (
            0 if c.favorite else (1 if c.is_last else 2),
            0 if c.scope == "personal" else 1,
            c.connection_name.lower(),
            c.model_name.lower(),
        )
    )
    return candidates


def _help_text() -> str:
    return (
        "可用指令（仅影响你在当前会话的设置）：\n"
        "• /models — 选择模型（可接关键词，如 /model glm high）\n"
        "• /effort — 调整思考强度（off / low / medium / high / xhigh / max）\n"
        "• /perm — 切换权限模式（read_only / request_review / turbo）\n"
        "• /status — 查看当前会话模型与权限状态\n"
        "• /help — 查看帮助"
    )


def _status_text(
    member: SessionMember,
    user: User,
) -> str:
    model_str = member.model_name or user.last_model_name or "默认模型"
    effort_str = member.model_variant or user.last_model_variant or "default"
    perm = member.permission_mode or user.default_permission_mode or "request_review"
    scope_note = "（当前会话独立设置）" if member.permission_mode else "（继承个人默认）"
    return (
        f"当前会话状态：\n"
        f"• 模型：{model_str}（思考：{effort_str}）\n"
        f"• 权限：{_PERM_LABELS.get(perm, perm)} {scope_note}"
    )


def _build_model_ui(
    candidates: list[ModelCandidate],
    *,
    current_label: str,
    channel_kind: str,
) -> CommandResult:
    shown = candidates[:MAX_DISCORD_OPTIONS]
    text_lines = [f"当前模型：{current_label}", "可选模型（⭐ 收藏与最近使用优先）："]
    for idx, cand in enumerate(shown[:MAX_TEXT_MENU_OPTIONS], start=1):
        text_lines.append(f"{idx}. {cand.short_label}")
    if len(candidates) > MAX_TEXT_MENU_OPTIONS:
        text_lines.append(f"… 共 {len(candidates)} 个，可用 /model 关键词 筛选")
    text_lines.append("回复编号（如 2 或 2 high）切换。")

    tg_markup: dict[str, Any] | None = None
    dc_components: list[dict[str, Any]] | None = None
    if channel_kind == "telegram":
        rows = [
            [{"text": cand.short_label[:40], "callback_data": f"ovo:m:{idx}"}]
            for idx, cand in enumerate(shown[:8])
        ]
        tg_markup = {"inline_keyboard": rows}
    elif channel_kind == "discord":
        options = [
            {
                "label": cand.model_name[:100],
                "description": f"{cand.connection_name} · {cand.scope}"[:100],
                "value": f"ovo:m:{idx}",
            }
            for idx, cand in enumerate(shown)
        ]
        dc_components = [
            {
                "type": 1,
                "components": [
                    {
                        "type": 3,
                        "custom_id": "ovo:select:model",
                        "placeholder": "选择模型（仅对你在此会话生效）",
                        "options": options,
                    }
                ],
            }
        ]
    return CommandResult(
        reply="\n".join(text_lines),
        telegram_markup=tg_markup,
        discord_components=dc_components,
    )


def _build_perm_ui(current_mode: str, *, channel_kind: str) -> CommandResult:
    text = (
        f"当前权限：{_PERM_LABELS.get(current_mode, current_mode)}\n"
        "切换仅影响你在当前会话的行为（加 default 可同时改全局默认，如 /perm default turbo）：\n"
        "• read_only — 只读\n"
        "• request_review — 敏感操作审批\n"
        "• turbo — 全自动"
    )
    tg_markup: dict[str, Any] | None = None
    dc_components: list[dict[str, Any]] | None = None
    if channel_kind == "telegram":
        tg_markup = {
            "inline_keyboard": [
                [
                    {
                        "text": ("✓ " if current_mode == mode else "") + mode,
                        "callback_data": f"ovo:p:{mode}",
                    }
                    for mode in _VALID_PERM_MODES
                ]
            ]
        }
    elif channel_kind == "discord":
        dc_components = [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 3 if current_mode == mode else 2,
                        "label": _PERM_LABELS[mode][:80],
                        "custom_id": f"ovo:p:{mode}",
                    }
                    for mode in _VALID_PERM_MODES
                ],
            }
        ]
    return CommandResult(
        reply=text,
        telegram_markup=tg_markup,
        discord_components=dc_components,
    )


def _build_effort_ui(
    levels: tuple[str, ...], current_effort: str, *, channel_kind: str
) -> CommandResult:
    opts = levels if levels else _DEFAULT_EFFORT_LEVELS
    text = (
        f"当前思考强度：{current_effort or 'default'}\n"
        f"可选档位：{' / '.join(opts)}\n"
        "示例：/effort high 或 /effort off"
    )
    tg_markup: dict[str, Any] | None = None
    dc_components: list[dict[str, Any]] | None = None
    if channel_kind == "telegram":
        row = [
            {"text": ("✓ " if current_effort == lv else "") + lv, "callback_data": f"ovo:e:{lv}"}
            for lv in opts[:6]
        ]
        tg_markup = {"inline_keyboard": [row[:3], row[3:]] if len(row) > 3 else [row]}
    elif channel_kind == "discord":
        dc_components = [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 3 if current_effort == lv else 2,
                        "label": lv,
                        "custom_id": f"ovo:e:{lv}",
                    }
                    for lv in opts[:5]
                ],
            }
        ]
    return CommandResult(
        reply=text,
        telegram_markup=tg_markup,
        discord_components=dc_components,
    )


def _apply_model_pick(
    member: SessionMember,
    user: User,
    item: dict[str, Any],
    *,
    variant: str | None = None,
) -> str:
    conn_id = uuid.UUID(str(item["connection_id"]))
    model_name = str(item["model_name"])
    conn_name = str(item.get("connection_name") or "")
    resolved_variant = None if variant in (None, "", "off") else variant
    member.model_connection_id = conn_id
    member.model_name = model_name
    member.model_variant = resolved_variant
    member.pending_command = None
    user.last_model_connection_id = conn_id
    user.last_model_name = model_name
    user.last_model_variant = resolved_variant
    effort_note = f"（思考：{resolved_variant}）" if resolved_variant else ""
    return f"已为你切换当前会话模型：{model_name} ({conn_name}){effort_note}"


async def handle_channel_command(
    database: Database,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    channel_kind: str,
    text: str,
) -> CommandResult | None:
    """Handle slash commands or fresh pending-menu numeric replies; None = normal chat."""
    parsed = parse_channel_command(text)

    async with database.session() as db:
        user = await db.get(User, user_id)
        if user is None:
            return None
        member = await ensure_session_member(db, session_id=session_id, user_id=user_id)

        if parsed is None:
            pending = member.pending_command if isinstance(member.pending_command, dict) else None
            if pending is None:
                return None
            expires_at = pending.get("expires_at")
            if not isinstance(expires_at, (int, float)) or time.time() > float(expires_at):
                member.pending_command = None
                await db.commit()
                return None
            pick_match = _NUMERIC_PICK_RE.match((text or "").strip())
            if not pick_match:
                # Normal message exits the pending menu silently.
                member.pending_command = None
                await db.commit()
                return None
            idx = int(pick_match.group(1)) - 1
            variant = pick_match.group(2).lower() if pick_match.group(2) else None
            raw_opts = pending.get("options")
            options = raw_opts if isinstance(raw_opts, list) else []
            if pending.get("kind") == "models" and 0 <= idx < len(options):
                reply = _apply_model_pick(member, user, dict(options[idx]), variant=variant)
                await db.commit()
                return CommandResult(reply=reply)
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="编号超出范围，已取消选择。重新发送 /models 查看列表。")

        if parsed.name == "help":
            await db.commit()
            return CommandResult(reply=_help_text())

        if parsed.name == "status":
            reply = _status_text(member, user)
            await db.commit()
            return CommandResult(reply=reply)

        if parsed.name == "perm":
            if not parsed.args:
                current = member.permission_mode or user.default_permission_mode or "request_review"
                await db.commit()
                return _build_perm_ui(current, channel_kind=channel_kind)
            parts = parsed.args.lower().split()
            update_default = False
            if parts[0] == "default" and len(parts) >= 2:
                update_default = True
                target = _PERM_ALIASES.get(parts[1])
            else:
                target = _PERM_ALIASES.get(parts[0])
            if not target:
                await db.commit()
                return CommandResult(
                    reply="未知权限模式。可选：read_only / request_review / turbo"
                )
            member.permission_mode = target
            if update_default:
                user.default_permission_mode = target
            await db.commit()
            suffix = "（并更新为全局默认）" if update_default else "（仅当前会话）"
            return CommandResult(reply=f"权限已切换为：{_PERM_LABELS[target]} {suffix}")

        if parsed.name == "effort":
            current_effort = member.model_variant or user.last_model_variant or "off"
            if not parsed.args:
                await db.commit()
                return _build_effort_ui(
                    _DEFAULT_EFFORT_LEVELS, current_effort, channel_kind=channel_kind
                )
            level = parsed.args.strip().lower()
            valid_levels = (
                "off",
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
                "ultra",
            )
            if level not in valid_levels:
                await db.commit()
                return CommandResult(
                    reply="未知思考档位。可选：off / low / medium / high / xhigh / max / ultra"
                )
            normalized = None if level in ("off", "none") else level
            member.model_variant = normalized
            user.last_model_variant = normalized
            await db.commit()
            return CommandResult(reply=f"思考强度已切换为：{normalized or 'off'}")

        # parsed.name == "models"
        candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
        if not candidates:
            await db.commit()
            return CommandResult(reply="当前没有可用模型，请先在 Web「设置 → 模型」配置 API Key。")

        if parsed.args:
            tokens = parsed.args.split()
            maybe_effort: str | None = None
            if len(tokens) >= 2 and tokens[-1].lower() in (
                "off",
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
                "ultra",
            ):
                maybe_effort = tokens[-1].lower()
                tokens = tokens[:-1]
            needle = " ".join(tokens).lower()
            matched = [
                c
                for c in candidates
                if needle in c.model_name.lower() or needle in c.connection_name.lower()
            ]
            if len(matched) == 1:
                chosen = matched[0]
                reply = _apply_model_pick(
                    member,
                    user,
                    {
                        "connection_id": chosen.connection_id,
                        "model_name": chosen.model_name,
                        "connection_name": chosen.connection_name,
                    },
                    variant=maybe_effort,
                )
                await db.commit()
                return CommandResult(reply=reply)
            if not matched:
                await db.commit()
                return CommandResult(reply=f"未找到匹配 “{needle}” 的模型，发送 /models 查看列表。")
            candidates = matched

        shown = candidates[:MAX_DISCORD_OPTIONS]
        member.pending_command = {
            "kind": "models",
            "expires_at": time.time() + PENDING_MENU_TTL_SECONDS,
            "options": [
                {
                    "connection_id": c.connection_id,
                    "model_name": c.model_name,
                    "connection_name": c.connection_name,
                }
                for c in shown
            ],
        }
        current_label = member.model_name or user.last_model_name or "默认模型"
        await db.commit()
        return _build_model_ui(candidates, current_label=current_label, channel_kind=channel_kind)


async def handle_callback_action(
    database: Database,
    *,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    data: str,
) -> CommandResult:
    """Apply a Telegram callback_query or Discord message-component selection."""
    parts = (data or "").split(":")
    if len(parts) < 3 or parts[0] != "ovo":
        return CommandResult(reply="无效操作。")
    kind, val = parts[1], parts[2]

    async with database.session() as db:
        user = await db.get(User, user_id)
        if user is None:
            return CommandResult(reply="请先绑定 OpenOctopus 账号。")
        member = await ensure_session_member(db, session_id=session_id, user_id=user_id)

        if kind == "p" and val in _VALID_PERM_MODES:
            member.permission_mode = val
            await db.commit()
            msg = f"权限已切换为：{_PERM_LABELS[val]}（仅当前会话）"
            return CommandResult(reply=msg, callback_toast=msg)

        if kind == "e":
            level = val.lower()
            normalized = None if level in ("off", "none") else level
            member.model_variant = normalized
            user.last_model_variant = normalized
            await db.commit()
            msg = f"思考强度已切换为：{normalized or 'off'}"
            return CommandResult(reply=msg, callback_toast=msg)

        if kind == "m":
            pending = member.pending_command if isinstance(member.pending_command, dict) else None
            raw_opts = pending.get("options") if pending else None
            options = raw_opts if isinstance(raw_opts, list) else []
            try:
                idx = int(val)
            except ValueError:
                await db.commit()
                return CommandResult(reply="无效模型选项。")
            if not (0 <= idx < len(options)):
                await db.commit()
                return CommandResult(reply="菜单已过期，请重新发送 /models。")
            msg = _apply_model_pick(member, user, dict(options[idx]))
            await db.commit()
            return CommandResult(reply=msg, callback_toast=msg)

        await db.commit()
        return CommandResult(reply="不支持的操作。")
