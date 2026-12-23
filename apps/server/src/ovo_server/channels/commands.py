"""Shared channel control command engine (Layer 1 text + Layer 2 native UI).

All commands are strictly scoped to ``(session_id, user_id)`` via ``SessionMember``:
- Web / DM sessions behave as per-session memory.
- Group chats isolate each invoker's model/billing and ``permission_mode``.
- Zero tokens spent, never persisted to chat history.
"""

from __future__ import annotations

import logging
import math
import re
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ovo_server.core.db import Database
from ovo_server.models import (
    MemberRole,
    Message,
    MessageKind,
    MessageRole,
    ModelConnection,
    OrgGroup,
    OrgGroupMember,
    Session,
    SessionMember,
    Team,
    TeamMember,
    TeamRole,
    User,
    effective_model_capabilities,
)
from ovo_server.services import session_service
from ovo_server.services.model_catalog import get_model_catalog

if TYPE_CHECKING:
    from ovo_server.core.config import Settings
    from ovo_server.core.nats import NatsBus

logger = logging.getLogger(__name__)

PENDING_MENU_TTL_SECONDS = 120.0
MAX_DISCORD_OPTIONS = 25
MAX_TEXT_MENU_OPTIONS = 10
PAGE_SIZE = 10

_PERSONAL_SOURCE_ID = "personal"
_PERSONAL_SOURCE_LABEL = "个人"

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
_VALID_EFFORT_INPUTS = frozenset(
    {"off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
)
_BACK_WORDS = frozenset({"0", "back", "返回"})
_NEXT_PAGE_WORDS = frozenset({"n", "next", "下一页"})
_PREV_PAGE_WORDS = frozenset({"p", "prev", "上一页"})

_CMD_RE = re.compile(
    r"^/(help|status|models?|effort|think|perm|permissions|new|compact|undo|rewind)"
    r"(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$",
    re.IGNORECASE,
)
_LONG_ARG_COMMANDS = frozenset({"new", "compact"})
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
    source_id: str = _PERSONAL_SOURCE_ID
    source_label: str = _PERSONAL_SOURCE_LABEL
    provider_group: str = ""

    @property
    def effective_provider_group(self) -> str:
        return (self.provider_group or self.connection_name or self.provider).strip()

    @property
    def encoded(self) -> str:
        return f"{self.connection_id}::{self.model_name}"

    @property
    def short_label(self) -> str:
        prefix = "⭐ " if self.favorite else ""
        return f"{prefix}{self.model_name} ({self.connection_name})"


@dataclass(frozen=True)
class ProviderBucket:
    provider_id: str
    provider_label: str
    models: tuple[ModelCandidate, ...]


@dataclass(frozen=True)
class SourceBucket:
    source_id: str
    source_label: str
    scope: str  # personal | org
    providers: tuple[ProviderBucket, ...]

    @property
    def model_count(self) -> int:
        return sum(len(p.models) for p in self.providers)


@dataclass(frozen=True)
class CommandResult:
    reply: str
    telegram_markup: dict[str, Any] | None = None
    discord_components: list[dict[str, Any]] | None = None
    callback_toast: str | None = None


def parse_channel_command(text: str) -> ParsedCommand | None:
    """Strictly parse a single-line control command (never strips mid-sentence prose)."""
    raw = (text or "").strip()
    if not raw or "\n" in raw or "\r" in raw or len(raw) > 500:
        return None
    match = _CMD_RE.match(raw)
    if not match:
        return None
    cmd = match.group(1).lower()
    if len(raw) > 80 and cmd not in _LONG_ARG_COMMANDS:
        return None
    args = (match.group(2) or "").strip()
    if cmd in ("model", "models"):
        return ParsedCommand(name="models", args=args)
    if cmd in ("effort", "think"):
        return ParsedCommand(name="effort", args=args)
    if cmd in ("perm", "permissions"):
        return ParsedCommand(name="perm", args=args)
    if cmd == "rewind":
        return ParsedCommand(name="undo", args=args)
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
    team_id: uuid.UUID | None,
    user: User,
) -> list[ModelCandidate]:
    """List personal BYOK + ALL joined org-shared models (enforcing ``org_groups``)."""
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

    # (conn, scope, source_id, source_label, source_order)
    conns: list[tuple[ModelConnection, str, str, str, int]] = []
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
        conns.append((conn, "personal", _PERSONAL_SOURCE_ID, _PERSONAL_SOURCE_LABEL, 0))

    # Include EVERY non-personal organization the user belongs to, regardless
    # of whether the active channel is personal WeChat or another org's bot.
    org_memberships = list(
        (
            await db.execute(
                select(Team, TeamMember.role)
                .join(TeamMember, TeamMember.team_id == Team.id)
                .where(
                    TeamMember.user_id == user.id,
                    Team.is_personal.is_(False),
                )
                .order_by(Team.name.asc())
            )
        ).all()
    )
    org_memberships.sort(
        key=lambda pair: (
            0 if (team_id is not None and pair[0].id == team_id) else 1,
            pair[0].name.lower(),
        )
    )
    for org_team, role in org_memberships:
        org_rows = (
            await db.execute(
                select(ModelConnection)
                .where(
                    ModelConnection.owner_type == "org",
                    ModelConnection.owner_id == org_team.id,
                    ModelConnection.enabled.is_(True),
                )
                .order_by(ModelConnection.is_default.desc(), ModelConnection.updated_at.desc())
            )
        ).scalars().all()
        if role in (TeamRole.ADMIN, TeamRole.OWNER):
            allowed_org_rows = list(org_rows)
        else:
            group_rows = (
                await db.execute(
                    select(OrgGroup)
                    .join(OrgGroupMember, OrgGroupMember.group_id == OrgGroup.id)
                    .where(OrgGroupMember.user_id == user.id, OrgGroup.team_id == org_team.id)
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
        src_order = 1 if (team_id is not None and org_team.id == team_id) else 2
        src_id = f"org:{org_team.id}"
        for conn in allowed_org_rows:
            conns.append((conn, "org", src_id, org_team.name, src_order))

    catalog = get_model_catalog()
    candidates: list[ModelCandidate] = []
    seen: set[str] = set()
    order_by_source: dict[str, int] = {}
    for conn, scope, source_id, source_label, src_order in conns:
        if "chat" not in effective_model_capabilities(conn.model_capabilities):
            continue
        order_by_source[source_id] = src_order
        is_custom = conn.provider in ("openai_compatible", "custom")
        model_ids: list[str] = []
        if is_custom:
            if conn.default_model:
                model_ids = [conn.default_model]
            elif conn.allowed_models:
                model_ids = [str(m).strip() for m in conn.allowed_models if str(m).strip()]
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

        provider_group = conn.name.strip() or conn.provider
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
                    source_id=source_id,
                    source_label=source_label,
                    provider_group=provider_group,
                )
            )

    candidates.sort(
        key=lambda c: (
            0 if c.favorite else (1 if c.is_last else 2),
            order_by_source.get(c.source_id, 2),
            c.source_label.lower(),
            c.effective_provider_group.lower(),
            c.model_name.lower(),
        )
    )
    return candidates


def _build_model_tree(
    candidates: list[ModelCandidate],
    *,
    active_team_id: uuid.UUID | None,
) -> tuple[list[ModelCandidate], list[SourceBucket]]:
    favorites = [c for c in candidates if c.favorite]
    active_src_id = f"org:{active_team_id}" if active_team_id is not None else None

    grouped: dict[str, tuple[str, str, dict[str, tuple[str, list[ModelCandidate]]]]] = {}
    for cand in candidates:
        entry = grouped.get(cand.source_id)
        if entry is None:
            entry = (cand.source_label, cand.scope, {})
            grouped[cand.source_id] = entry
        _, _, prv_map = entry
        prv_label = cand.effective_provider_group
        prv_id = prv_label.lower()
        prv_entry = prv_map.get(prv_id)
        if prv_entry is None:
            prv_entry = (prv_label, [])
            prv_map[prv_id] = prv_entry
        prv_entry[1].append(cand)

    def _source_sort_key(item: tuple[str, tuple[str, str, Any]]) -> tuple[int, str]:
        src_id, (src_label, scope, _) = item
        if scope == "personal":
            return (0, "")
        if active_src_id is not None and src_id == active_src_id:
            return (1, src_label.lower())
        return (2, src_label.lower())

    sources: list[SourceBucket] = []
    for src_id, (src_label, scope, prv_map) in sorted(grouped.items(), key=_source_sort_key):
        providers: list[ProviderBucket] = []
        for prv_id, (prv_label, items) in sorted(prv_map.items(), key=lambda kv: kv[0]):
            items_sorted = sorted(
                items,
                key=lambda c: (
                    0 if c.favorite else (1 if c.is_last else 2),
                    c.model_name.lower(),
                ),
            )
            providers.append(
                ProviderBucket(
                    provider_id=prv_id,
                    provider_label=prv_label,
                    models=tuple(items_sorted),
                )
            )
        sources.append(
            SourceBucket(
                source_id=src_id,
                source_label=src_label,
                scope=scope,
                providers=tuple(providers),
            )
        )
    return favorites, sources


def _current_model_label(
    member: SessionMember, user: User, candidates: list[ModelCandidate]
) -> str:
    if member.model_connection_id and member.model_name:
        target_key = f"{member.model_connection_id}::{member.model_name}"
    elif user.last_model_connection_id and user.last_model_name:
        target_key = f"{user.last_model_connection_id}::{user.last_model_name}"
    else:
        return member.model_name or user.last_model_name or "默认模型"
    for cand in candidates:
        if cand.encoded == target_key:
            return f"{cand.model_name} ({cand.connection_name} · {cand.source_label})"
    return member.model_name or user.last_model_name or "默认模型"


def _help_text() -> str:
    return (
        "可用指令（仅影响你在当前会话的设置）：\n"
        "• /models — 分级选择模型（收藏与来源 → 提供商 → 模型；可搜 /models 关键词）\n"
        "• /effort — 调整思考强度（off / low / medium / high / xhigh / max）\n"
        "• /perm — 切换权限模式（read_only / request_review / turbo）\n"
        "• /new [标签] — 开启新话题（清空上下文）\n"
        "• /compact [方向] — 立即压缩对话历史\n"
        "• /undo — 回退上一轮对话（/rewind 同义）\n"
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


def _item_from_candidate(cand: ModelCandidate) -> dict[str, str]:
    return {
        "connection_id": cand.connection_id,
        "model_name": cand.model_name,
        "connection_name": cand.connection_name,
        "source_label": cand.source_label,
    }


def _find_source(sources: list[SourceBucket], source_id: str | None) -> SourceBucket | None:
    if not source_id:
        return None
    for src in sources:
        if src.source_id == source_id:
            return src
    return None


def _find_provider(src: SourceBucket, provider_id: str | None) -> ProviderBucket | None:
    if not provider_id:
        return None
    target = provider_id.lower()
    for prv in src.providers:
        if prv.provider_id == target:
            return prv
    return None


def _filter_candidates(candidates: list[ModelCandidate], needle: str) -> list[ModelCandidate]:
    q = needle.strip().lower()
    if not q:
        return candidates
    return [
        c
        for c in candidates
        if q in c.model_name.lower()
        or q in c.connection_name.lower()
        or q in c.effective_provider_group.lower()
        or q in c.source_label.lower()
    ]


def _render_root_menu(
    member: SessionMember,
    favorites: list[ModelCandidate],
    sources: list[SourceBucket],
    *,
    current_label: str,
    channel_kind: str,
) -> CommandResult:
    shown_favs = favorites[:MAX_TEXT_MENU_OPTIONS]
    shown_sources = sources[:MAX_DISCORD_OPTIONS]
    member.pending_command = {
        "kind": "models_menu",
        "level": "root",
        "back_stack": [],
        "expires_at": time.time() + PENDING_MENU_TTL_SECONDS,
        "fav_options": [_item_from_candidate(c) for c in shown_favs],
        "source_options": [
            {"source_id": s.source_id, "source_label": s.source_label} for s in shown_sources
        ],
    }

    lines = [f"当前模型：{current_label}"]
    next_idx = 1
    if shown_favs:
        lines.append("")
        lines.append("⭐ 收藏模型（回复编号直接切换，可加思考档位如 1 high）：")
        for cand in shown_favs:
            lines.append(
                f"{next_idx}. {cand.model_name} ({cand.connection_name} · {cand.source_label})"
            )
            next_idx += 1

    lines.append("")
    lines.append("📂 按来源浏览（回复编号进入）：")
    for src in shown_sources:
        lines.append(
            f"{next_idx}. {src.source_label}"
            f"（{len(src.providers)} 个提供商 · {src.model_count} 个模型）"
        )
        next_idx += 1
    lines.append("")
    lines.append("💡 也可直接搜：/models deepseek")

    tg_markup: dict[str, Any] | None = None
    dc_components: list[dict[str, Any]] | None = None
    if channel_kind == "telegram":
        rows: list[list[dict[str, str]]] = [
            [
                {
                    "text": f"⭐ {cand.model_name} ({cand.source_label})"[:40],
                    "callback_data": f"ovo:m:{idx}",
                }
            ]
            for idx, cand in enumerate(shown_favs[:6])
        ]
        for idx, src in enumerate(shown_sources[:8]):
            rows.append(
                [
                    {
                        "text": f"📂 {src.source_label} ({src.model_count})"[:40],
                        "callback_data": f"ovo:src:{idx}",
                    }
                ]
            )
        tg_markup = {"inline_keyboard": rows}
    elif channel_kind == "discord":
        dc_components = []
        if shown_favs:
            dc_components.append(
                {
                    "type": 1,
                    "components": [
                        {
                            "type": 3,
                            "custom_id": "ovo:select:fav",
                            "placeholder": "⭐ 收藏模型（直接切换）",
                            "options": [
                                {
                                    "label": cand.model_name[:100],
                                    "description": (
                                        f"{cand.connection_name} · {cand.source_label}"
                                    )[:100],
                                    "value": f"ovo:m:{idx}",
                                }
                                for idx, cand in enumerate(shown_favs[:MAX_DISCORD_OPTIONS])
                            ],
                        }
                    ],
                }
            )
        if shown_sources:
            dc_components.append(
                {
                    "type": 1,
                    "components": [
                        {
                            "type": 3,
                            "custom_id": "ovo:select:src",
                            "placeholder": "📂 选择模型来源（个人 / 组织）",
                            "options": [
                                {
                                    "label": src.source_label[:100],
                                    "description": (
                                        f"{len(src.providers)} 个提供商 · {src.model_count} 个模型"
                                    )[:100],
                                    "value": f"ovo:src:{idx}",
                                }
                                for idx, src in enumerate(shown_sources[:MAX_DISCORD_OPTIONS])
                            ],
                        }
                    ],
                }
            )
    return CommandResult(
        reply="\n".join(lines),
        telegram_markup=tg_markup,
        discord_components=dc_components,
    )


def _render_providers_menu(
    member: SessionMember,
    src: SourceBucket,
    *,
    back_stack: list[dict[str, Any]],
    current_label: str,
    channel_kind: str,
) -> CommandResult:
    shown = src.providers[:MAX_DISCORD_OPTIONS]
    member.pending_command = {
        "kind": "models_menu",
        "level": "providers",
        "source_id": src.source_id,
        "back_stack": back_stack,
        "expires_at": time.time() + PENDING_MENU_TTL_SECONDS,
        "provider_options": [
            {
                "source_id": src.source_id,
                "provider_id": p.provider_id,
                "provider_label": p.provider_label,
            }
            for p in shown
        ],
    }

    lines = [
        f"当前模型：{current_label}",
        f"📂 {src.source_label} — 选择提供商：",
    ]
    for idx, prv in enumerate(shown, start=1):
        lines.append(f"{idx}. {prv.provider_label}（{len(prv.models)} 个模型）")
    footer = "回复编号进入，回复 0 返回上一级。" if back_stack else "回复编号进入。"
    lines.append("")
    lines.append(footer)

    tg_markup: dict[str, Any] | None = None
    dc_components: list[dict[str, Any]] | None = None
    if channel_kind == "telegram":
        rows: list[list[dict[str, str]]] = [
            [
                {
                    "text": f"🔌 {prv.provider_label} ({len(prv.models)})"[:40],
                    "callback_data": f"ovo:prv:{idx}",
                }
            ]
            for idx, prv in enumerate(shown[:8])
        ]
        if back_stack:
            rows.append([{"text": "← 返回", "callback_data": "ovo:bk:0"}])
        tg_markup = {"inline_keyboard": rows}
    elif channel_kind == "discord":
        dc_components = [
            {
                "type": 1,
                "components": [
                    {
                        "type": 3,
                        "custom_id": "ovo:select:prv",
                        "placeholder": f"选择提供商（{src.source_label}）"[:100],
                        "options": [
                            {
                                "label": prv.provider_label[:100],
                                "description": f"{len(prv.models)} 个模型"[:100],
                                "value": f"ovo:prv:{idx}",
                            }
                            for idx, prv in enumerate(shown)
                        ],
                    }
                ],
            }
        ]
        if back_stack:
            dc_components.append(
                {
                    "type": 1,
                    "components": [
                        {
                            "type": 2,
                            "style": 2,
                            "label": "返回",
                            "custom_id": "ovo:bk:0",
                        }
                    ],
                }
            )
    return CommandResult(
        reply="\n".join(lines),
        telegram_markup=tg_markup,
        discord_components=dc_components,
    )


def _render_models_menu(
    member: SessionMember,
    models: list[ModelCandidate],
    *,
    level: str,  # models | search
    title: str,
    page: int,
    back_stack: list[dict[str, Any]],
    current_label: str,
    channel_kind: str,
    source_id: str | None = None,
    provider_id: str | None = None,
    query: str | None = None,
) -> CommandResult:
    total = len(models)
    total_pages = max(1, math.ceil(total / PAGE_SIZE))
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * PAGE_SIZE
    page_items = models[start : start + PAGE_SIZE]

    member.pending_command = {
        "kind": "models_menu",
        "level": level,
        "source_id": source_id,
        "provider_id": provider_id,
        "query": query,
        "page": safe_page,
        "total_pages": total_pages,
        "back_stack": back_stack,
        "expires_at": time.time() + PENDING_MENU_TTL_SECONDS,
        "model_options": [_item_from_candidate(c) for c in page_items],
    }

    page_suffix = (
        f" — 第 {safe_page + 1}/{total_pages} 页（共 {total} 个）"
        if total_pages > 1
        else ""
    )
    lines = [
        f"当前模型：{current_label}",
        f"{title}{page_suffix}：",
    ]
    for idx, cand in enumerate(page_items, start=1):
        lines.append(f"{idx}. {cand.short_label}")

    hints: list[str] = ["回复编号切换（如 1 high）"]
    if safe_page + 1 < total_pages:
        hints.append("n 下一页")
    if safe_page > 0:
        hints.append("p 上一页")
    if back_stack:
        hints.append("0 返回")
    lines.append("")
    lines.append("，".join(hints) + "。")

    tg_markup: dict[str, Any] | None = None
    dc_components: list[dict[str, Any]] | None = None
    if channel_kind == "telegram":
        rows: list[list[dict[str, str]]] = [
            [{"text": cand.short_label[:40], "callback_data": f"ovo:m:{idx}"}]
            for idx, cand in enumerate(page_items)
        ]
        nav_row: list[dict[str, str]] = []
        if safe_page > 0:
            nav_row.append({"text": "‹ 上一页", "callback_data": f"ovo:pg:{safe_page - 1}"})
        if safe_page + 1 < total_pages:
            nav_row.append({"text": "下一页 ›", "callback_data": f"ovo:pg:{safe_page + 1}"})
        if back_stack:
            nav_row.append({"text": "← 返回", "callback_data": "ovo:bk:0"})
        if nav_row:
            rows.append(nav_row)
        tg_markup = {"inline_keyboard": rows}
    elif channel_kind == "discord":
        dc_components = [
            {
                "type": 1,
                "components": [
                    {
                        "type": 3,
                        "custom_id": "ovo:select:model",
                        "placeholder": "选择模型（仅对你在此会话生效）",
                        "options": [
                            {
                                "label": cand.model_name[:100],
                                "description": (
                                    f"{cand.connection_name} · {cand.source_label}"
                                )[:100],
                                "value": f"ovo:m:{idx}",
                            }
                            for idx, cand in enumerate(page_items)
                        ],
                    }
                ],
            }
        ]
        dc_nav: list[dict[str, Any]] = []
        if safe_page > 0:
            dc_nav.append(
                {
                    "type": 2,
                    "style": 2,
                    "label": "上一页",
                    "custom_id": f"ovo:pg:{safe_page - 1}",
                }
            )
        if safe_page + 1 < total_pages:
            dc_nav.append(
                {
                    "type": 2,
                    "style": 2,
                    "label": "下一页",
                    "custom_id": f"ovo:pg:{safe_page + 1}",
                }
            )
        if back_stack:
            dc_nav.append(
                {
                    "type": 2,
                    "style": 2,
                    "label": "返回",
                    "custom_id": "ovo:bk:0",
                }
            )
        if dc_nav:
            dc_components.append({"type": 1, "components": dc_nav})
    return CommandResult(
        reply="\n".join(lines),
        telegram_markup=tg_markup,
        discord_components=dc_components,
    )


def _enter_entry_menu(
    member: SessionMember,
    user: User,
    candidates: list[ModelCandidate],
    *,
    active_team_id: uuid.UUID | None,
    channel_kind: str,
) -> CommandResult:
    favorites, sources = _build_model_tree(candidates, active_team_id=active_team_id)
    current_label = _current_model_label(member, user, candidates)
    if not favorites and len(sources) == 1:
        only_src = sources[0]
        if len(only_src.providers) == 1:
            only_prv = only_src.providers[0]
            return _render_models_menu(
                member,
                list(only_prv.models),
                level="models",
                title=f"🔌 {only_prv.provider_label}（{only_src.source_label}）",
                page=0,
                back_stack=[],
                current_label=current_label,
                channel_kind=channel_kind,
                source_id=only_src.source_id,
                provider_id=only_prv.provider_id,
            )
        return _render_providers_menu(
            member,
            only_src,
            back_stack=[],
            current_label=current_label,
            channel_kind=channel_kind,
        )
    return _render_root_menu(
        member,
        favorites,
        sources,
        current_label=current_label,
        channel_kind=channel_kind,
    )


def _enter_source_menu(
    member: SessionMember,
    user: User,
    candidates: list[ModelCandidate],
    src: SourceBucket,
    *,
    back_stack: list[dict[str, Any]],
    channel_kind: str,
) -> CommandResult:
    current_label = _current_model_label(member, user, candidates)
    if len(src.providers) == 1:
        only_prv = src.providers[0]
        return _render_models_menu(
            member,
            list(only_prv.models),
            level="models",
            title=f"🔌 {only_prv.provider_label}（{src.source_label}）",
            page=0,
            back_stack=back_stack,
            current_label=current_label,
            channel_kind=channel_kind,
            source_id=src.source_id,
            provider_id=only_prv.provider_id,
        )
    return _render_providers_menu(
        member,
        src,
        back_stack=back_stack,
        current_label=current_label,
        channel_kind=channel_kind,
    )


def _render_frame(
    member: SessionMember,
    user: User,
    candidates: list[ModelCandidate],
    frame: dict[str, Any],
    *,
    back_stack: list[dict[str, Any]],
    active_team_id: uuid.UUID | None,
    channel_kind: str,
    page_override: int | None = None,
) -> CommandResult:
    favorites, sources = _build_model_tree(candidates, active_team_id=active_team_id)
    current_label = _current_model_label(member, user, candidates)
    level = str(frame.get("level") or "root")

    if level == "root":
        return _render_root_menu(
            member,
            favorites,
            sources,
            current_label=current_label,
            channel_kind=channel_kind,
        )
    if level == "providers":
        src = _find_source(sources, str(frame.get("source_id") or ""))
        if src is None:
            return _enter_entry_menu(
                member,
                user,
                candidates,
                active_team_id=active_team_id,
                channel_kind=channel_kind,
            )
        return _render_providers_menu(
            member,
            src,
            back_stack=back_stack,
            current_label=current_label,
            channel_kind=channel_kind,
        )
    if level == "models":
        src = _find_source(sources, str(frame.get("source_id") or ""))
        if src is None:
            return _enter_entry_menu(
                member,
                user,
                candidates,
                active_team_id=active_team_id,
                channel_kind=channel_kind,
            )
        prv = _find_provider(src, str(frame.get("provider_id") or ""))
        if prv is None:
            return _enter_source_menu(
                member,
                user,
                candidates,
                src,
                back_stack=back_stack,
                channel_kind=channel_kind,
            )
        raw_page = page_override if page_override is not None else frame.get("page", 0)
        page = int(raw_page) if isinstance(raw_page, (int, float)) else 0
        return _render_models_menu(
            member,
            list(prv.models),
            level="models",
            title=f"🔌 {prv.provider_label}（{src.source_label}）",
            page=page,
            back_stack=back_stack,
            current_label=current_label,
            channel_kind=channel_kind,
            source_id=src.source_id,
            provider_id=prv.provider_id,
        )
    if level == "search":
        query = str(frame.get("query") or "")
        matched = _filter_candidates(candidates, query)
        if not matched:
            return _enter_entry_menu(
                member,
                user,
                candidates,
                active_team_id=active_team_id,
                channel_kind=channel_kind,
            )
        raw_page = page_override if page_override is not None else frame.get("page", 0)
        page = int(raw_page) if isinstance(raw_page, (int, float)) else 0
        return _render_models_menu(
            member,
            matched,
            level="search",
            title=f"🔍 搜索 “{query}”",
            page=page,
            back_stack=back_stack,
            current_label=current_label,
            channel_kind=channel_kind,
            query=query,
        )
    return _enter_entry_menu(
        member,
        user,
        candidates,
        active_team_id=active_team_id,
        channel_kind=channel_kind,
    )


def _pending_dict_list(pending: dict[str, Any], key: str) -> list[dict[str, Any]]:
    raw = pending.get(key)
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _get_back_stack(pending: dict[str, Any]) -> list[dict[str, Any]]:
    return _pending_dict_list(pending, "back_stack")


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
    resolved_variant = None if variant in (None, "", "off", "none") else variant
    member.model_connection_id = conn_id
    member.model_name = model_name
    member.model_variant = resolved_variant
    member.pending_command = None
    user.last_model_connection_id = conn_id
    user.last_model_name = model_name
    user.last_model_variant = resolved_variant
    effort_note = f"（思考：{resolved_variant}）" if resolved_variant else ""
    return f"已为你切换当前会话模型：{model_name} ({conn_name}){effort_note}"


def _refresh_menu_ttl(member: SessionMember, pending: dict[str, Any]) -> None:
    updated = dict(pending)
    updated["expires_at"] = time.time() + PENDING_MENU_TTL_SECONDS
    member.pending_command = updated


async def _handle_pending_menu_text(
    db: AsyncSession,
    *,
    member: SessionMember,
    user: User,
    pending: dict[str, Any],
    team_id: uuid.UUID,
    channel_kind: str,
    text: str,
) -> CommandResult | None:
    raw = (text or "").strip()
    lowered = raw.lower()
    kind = str(pending.get("kind") or "")

    # Legacy flat menu compatibility.
    if kind == "models":
        pick_match = _NUMERIC_PICK_RE.match(raw)
        if not pick_match:
            member.pending_command = None
            await db.commit()
            return None
        idx = int(pick_match.group(1)) - 1
        variant = pick_match.group(2).lower() if pick_match.group(2) else None
        raw_opts = pending.get("options")
        options = raw_opts if isinstance(raw_opts, list) else []
        if 0 <= idx < len(options):
            reply = _apply_model_pick(member, user, dict(options[idx]), variant=variant)
            await db.commit()
            return CommandResult(reply=reply)
        member.pending_command = None
        await db.commit()
        return CommandResult(reply="编号超出范围，已取消选择。重新发送 /models 查看列表。")

    if kind != "models_menu":
        return None

    level = str(pending.get("level") or "root")
    back_stack = _get_back_stack(pending)

    # Back navigation.
    if lowered in _BACK_WORDS:
        if not back_stack:
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="已取消模型选择。重新发送 /models 查看列表。")
        candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
        if not candidates:
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="当前没有可用模型，请先在 Web「设置 → 模型」配置 API Key。")
        prev_frame = back_stack.pop()
        res = _render_frame(
            member,
            user,
            candidates,
            prev_frame,
            back_stack=back_stack,
            active_team_id=team_id,
            channel_kind=channel_kind,
        )
        await db.commit()
        return res

    # Pagination inside models / search views.
    if level in ("models", "search") and (
        lowered in _NEXT_PAGE_WORDS or lowered in _PREV_PAGE_WORDS
    ):
        page = int(pending.get("page") or 0)
        total_pages = max(1, int(pending.get("total_pages") or 1))
        if lowered in _NEXT_PAGE_WORDS:
            if page + 1 >= total_pages:
                _refresh_menu_ttl(member, pending)
                await db.commit()
                hint_parts = ["回复编号切换"]
                if page > 0:
                    hint_parts.append("p 上一页")
                if back_stack:
                    hint_parts.append("0 返回")
                return CommandResult(reply=f"已经是最后一页了。{'，'.join(hint_parts)}。")
            target_page = page + 1
        else:
            if page <= 0:
                _refresh_menu_ttl(member, pending)
                await db.commit()
                hint_parts = ["回复编号切换"]
                if page + 1 < total_pages:
                    hint_parts.append("n 下一页")
                if back_stack:
                    hint_parts.append("0 返回")
                return CommandResult(reply=f"已经是第一页了。{'，'.join(hint_parts)}。")
            target_page = page - 1
        candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
        if not candidates:
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="当前没有可用模型，请先在 Web「设置 → 模型」配置 API Key。")
        res = _render_frame(
            member,
            user,
            candidates,
            pending,
            back_stack=back_stack,
            active_team_id=team_id,
            channel_kind=channel_kind,
            page_override=target_page,
        )
        await db.commit()
        return res

    # Numeric selection (with optional effort variant for model picks).
    pick_match = _NUMERIC_PICK_RE.match(raw)
    if pick_match:
        idx = int(pick_match.group(1)) - 1
        variant = pick_match.group(2).lower() if pick_match.group(2) else None
        if level == "root":
            fav_opts = [
                dict(x) for x in (pending.get("fav_options") or []) if isinstance(x, dict)
            ]
            src_opts = [
                dict(x) for x in (pending.get("source_options") or []) if isinstance(x, dict)
            ]
            if 0 <= idx < len(fav_opts):
                reply = _apply_model_pick(member, user, fav_opts[idx], variant=variant)
                await db.commit()
                return CommandResult(reply=reply)
            src_idx = idx - len(fav_opts)
            if 0 <= src_idx < len(src_opts) and variant is None:
                candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
                _, sources = _build_model_tree(candidates, active_team_id=team_id)
                src = _find_source(sources, str(src_opts[src_idx].get("source_id") or ""))
                if src is None:
                    member.pending_command = None
                    await db.commit()
                    return CommandResult(reply="来源列表已更新，请重新发送 /models。")
                res = _enter_source_menu(
                    member,
                    user,
                    candidates,
                    src,
                    back_stack=[{"level": "root"}],
                    channel_kind=channel_kind,
                )
                await db.commit()
                return res
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="编号超出范围，已取消选择。重新发送 /models 查看列表。")

        if level == "providers":
            prv_opts = [
                dict(x) for x in (pending.get("provider_options") or []) if isinstance(x, dict)
            ]
            if 0 <= idx < len(prv_opts) and variant is None:
                candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
                _, sources = _build_model_tree(candidates, active_team_id=team_id)
                src_id = str(prv_opts[idx].get("source_id") or "")
                prv_id = str(prv_opts[idx].get("provider_id") or "")
                src = _find_source(sources, src_id)
                prv = _find_provider(src, prv_id) if src is not None else None
                if src is None or prv is None:
                    member.pending_command = None
                    await db.commit()
                    return CommandResult(reply="提供商列表已更新，请重新发送 /models。")
                next_back = [*back_stack, {"level": "providers", "source_id": src.source_id}]
                current_label = _current_model_label(member, user, candidates)
                res = _render_models_menu(
                    member,
                    list(prv.models),
                    level="models",
                    title=f"🔌 {prv.provider_label}（{src.source_label}）",
                    page=0,
                    back_stack=next_back,
                    current_label=current_label,
                    channel_kind=channel_kind,
                    source_id=src.source_id,
                    provider_id=prv.provider_id,
                )
                await db.commit()
                return res
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="编号超出范围，已取消选择。重新发送 /models 查看列表。")

        # level in ("models", "search")
        model_opts = [
            dict(x) for x in (pending.get("model_options") or []) if isinstance(x, dict)
        ]
        if 0 <= idx < len(model_opts):
            reply = _apply_model_pick(member, user, model_opts[idx], variant=variant)
            await db.commit()
            return CommandResult(reply=reply)
        member.pending_command = None
        await db.commit()
        return CommandResult(reply="编号超出范围，已取消选择。重新发送 /models 查看列表。")

    # Tolerant exact label match (supports optional leading "/", e.g. "/OvO Beta").
    label_needle = raw.lstrip("/").strip().lower()
    if label_needle and "\n" not in raw and "\r" not in raw and len(raw) <= 80:
        if level == "root":
            src_opts = [
                dict(x) for x in (pending.get("source_options") or []) if isinstance(x, dict)
            ]
            for item in src_opts:
                s_label = str(item.get("source_label") or "")
                s_id = str(item.get("source_id") or "")
                if label_needle == s_label.lower() or (
                    s_id == _PERSONAL_SOURCE_ID and label_needle == "personal"
                ):
                    candidates = await list_callable_models_for_user(
                        db, team_id=team_id, user=user
                    )
                    _, sources = _build_model_tree(candidates, active_team_id=team_id)
                    src = _find_source(sources, s_id)
                    if src is not None:
                        res = _enter_source_menu(
                            member,
                            user,
                            candidates,
                            src,
                            back_stack=[{"level": "root"}],
                            channel_kind=channel_kind,
                        )
                        await db.commit()
                        return res
        elif level == "providers":
            prv_opts = [
                dict(x) for x in (pending.get("provider_options") or []) if isinstance(x, dict)
            ]
            for item in prv_opts:
                p_label = str(item.get("provider_label") or "")
                if label_needle == p_label.lower():
                    candidates = await list_callable_models_for_user(
                        db, team_id=team_id, user=user
                    )
                    _, sources = _build_model_tree(candidates, active_team_id=team_id)
                    src = _find_source(sources, str(item.get("source_id") or ""))
                    prv = (
                        _find_provider(src, str(item.get("provider_id") or ""))
                        if src is not None
                        else None
                    )
                    if src is not None and prv is not None:
                        next_back = [
                            *back_stack,
                            {"level": "providers", "source_id": src.source_id},
                        ]
                        current_label = _current_model_label(member, user, candidates)
                        res = _render_models_menu(
                            member,
                            list(prv.models),
                            level="models",
                            title=f"🔌 {prv.provider_label}（{src.source_label}）",
                            page=0,
                            back_stack=next_back,
                            current_label=current_label,
                            channel_kind=channel_kind,
                            source_id=src.source_id,
                            provider_id=prv.provider_id,
                        )
                        await db.commit()
                        return res

    # Normal message exits the pending menu silently.
    member.pending_command = None
    await db.commit()
    return None


async def _handle_new_topic_command(
    database: Database,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    args: str,
    bus: NatsBus | None,
) -> CommandResult | None:
    new_thread_id = uuid.uuid4()
    async with database.session() as db:
        user = await db.get(User, user_id)
        if user is None:
            return None
        member = await ensure_session_member(db, session_id=session_id, user_id=user_id)
        session_row = await db.get(Session, session_id)
        if session_row is None:
            await db.commit()
            return CommandResult(reply="当前会话不存在。")
        session_row.active_thread_id = new_thread_id
        member.pending_command = None
        divider = await session_service.store_message(
            db,
            team_id=team_id,
            session_id=session_id,
            author_id=user_id,
            role=MessageRole.SYSTEM,
            kind=MessageKind.SYSTEM,
            content=args or "新话题",
            detail={"event": "topic_divider", "label": args or None},
        )
        divider.thread_id = new_thread_id
        await db.commit()

    if bus is not None:
        from ovo_server.core.nats import team_session_events_subject

        await bus.publish_event(
            team_session_events_subject(str(team_id), str(session_id)),
            {
                "type": "session.topic_changed",
                "team_id": str(team_id),
                "session_id": str(session_id),
                "active_thread_id": str(new_thread_id),
            },
        )
    return CommandResult(reply="✨ 已开启新话题（上下文已清空）。")


async def _handle_compact_command(
    database: Database,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    args: str,
    bus: NatsBus | None,
    settings: Settings | None,
) -> CommandResult | None:
    from ovo_server.agent.model_router import build_chat_model
    from ovo_server.agent.runtime import AgentRuntime, RunRequest
    from ovo_server.services.model_resolver import (
        ModelAccessDeniedError,
        NoModelConfiguredError,
        resolve_model_config,
    )

    if bus is None or settings is None:
        return CommandResult(reply="🧹 当前无法压缩上下文（缺少运行环境）。")

    resolved: Any = None
    thread_id = session_id
    permission_mode = "request_review"
    try:
        async with database.session() as db:
            user = await db.get(User, user_id)
            if user is None:
                return None
            member = await ensure_session_member(db, session_id=session_id, user_id=user_id)
            session_row = await db.get(Session, session_id)
            if session_row is not None:
                thread_id = session_service.effective_thread_id(session_row)
            permission_mode = (
                member.permission_mode or user.default_permission_mode or "request_review"
            )
            try:
                resolved = await resolve_model_config(
                    db,
                    settings,
                    team_id=team_id,
                    user_id=user_id,
                    connection_id=member.model_connection_id,
                    model_name=member.model_name,
                    variant=member.model_variant,
                    fallback_on_stale_connection=True,
                )
            except (NoModelConfiguredError, ModelAccessDeniedError):
                member.pending_command = None
                await db.commit()
                return CommandResult(
                    reply=(
                        "当前没有可用的模型，请先在 Web「设置 → 模型」配置 API Key，"
                        "或加入已配置共享模型的组织。"
                    )
                )
            member.pending_command = None
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — never crash ingress on command failure
        logger.warning("channel compact resolve failed: %s", exc)
        return CommandResult(reply="🧹 上下文压缩失败，请稍后重试。")

    if resolved is None:
        return CommandResult(reply="🧹 当前无法压缩上下文（未解析到模型）。")

    try:
        # DB session is closed before any model construction / LLM I/O.
        model = build_chat_model(resolved)
        runtime = AgentRuntime(database, bus, settings)
        request = RunRequest(
            team_id=team_id,
            session_id=session_id,
            user_id=user_id,
            content="",
            permission_mode=permission_mode,
            thread_id=thread_id,
        )
        result = await runtime.compact_session(
            request,
            model,
            instructions=args or None,
        )
    except Exception as exc:  # noqa: BLE001 — never crash ingress on command failure
        logger.warning("channel compact failed: %s", exc)
        return CommandResult(reply="🧹 上下文压缩失败，请稍后重试。")

    if result.get("compacted"):
        return CommandResult(reply="🧹 已完成上下文压缩。")
    reason = str(result.get("reason") or "")
    if reason == "too_few_messages":
        return CommandResult(reply="🧹 对话消息太少，无需压缩。")
    return CommandResult(reply=f"🧹 已跳过上下文压缩（{reason or '无需压缩'}）。")


async def _handle_undo_command(
    database: Database,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    bus: NatsBus | None,
    settings: Settings | None,
) -> CommandResult | None:
    new_thread_id = uuid.uuid4()
    target_id: uuid.UUID | None = None
    old_thread_id: uuid.UUID | None = None
    old_checkpoint_id: str | None = None
    fallback_pairs: list[tuple[str, str]] = []
    ids_to_delete: list[uuid.UUID] = []

    async with database.session() as db:
        user = await db.get(User, user_id)
        if user is None:
            return None
        member = await ensure_session_member(db, session_id=session_id, user_id=user_id)
        all_msgs = list(
            (
                await db.execute(
                    select(Message)
                    .where(Message.session_id == session_id, Message.team_id == team_id)
                    .order_by(Message.created_at.asc(), Message.id.asc())
                )
            )
            .scalars()
            .all()
        )
        last_divider_idx = -1
        for idx, msg in enumerate(all_msgs):
            if (
                msg.kind == MessageKind.SYSTEM
                and isinstance(msg.detail, dict)
                and msg.detail.get("event") == "topic_divider"
            ):
                last_divider_idx = idx
        scoped_start = last_divider_idx + 1
        target_idx: int | None = None
        for idx in range(len(all_msgs) - 1, scoped_start - 1, -1):
            msg = all_msgs[idx]
            if msg.role == MessageRole.USER and msg.kind == MessageKind.MESSAGE:
                target_idx = idx
                break
        if target_idx is None:
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="当前没有可回退的消息。")

        target = all_msgs[target_idx]
        target_id = target.id
        old_thread_id = target.thread_id
        old_checkpoint_id = target.checkpoint_id
        ids_to_delete = [msg.id for msg in all_msgs[target_idx:]]
        fallback_pairs = [
            (msg.role.value, msg.content)
            for msg in all_msgs[scoped_start:target_idx]
            if msg.kind == MessageKind.MESSAGE
            and msg.role in (MessageRole.USER, MessageRole.ASSISTANT)
        ]
        member.pending_command = None
        await db.commit()

    if bus is not None and settings is not None:
        try:
            from ovo_server.agent.runtime import AgentRuntime

            runtime = AgentRuntime(database, bus, settings)
            await runtime.rewind_to_checkpoint(
                old_thread_id=old_thread_id,
                checkpoint_id=old_checkpoint_id,
                new_thread_id=new_thread_id,
                fallback_messages=fallback_pairs,
            )
        except Exception as exc:  # noqa: BLE001 — never crash ingress on rewind failure
            logger.warning("channel undo rewind failed: %s", exc)
            return CommandResult(reply="↩️ 回退失败，请稍后重试。")

    async with database.session() as db:
        await db.execute(delete(Message).where(Message.id.in_(ids_to_delete)))
        row = await db.get(Session, session_id)
        if row is not None:
            row.active_thread_id = new_thread_id
        await db.commit()

    if bus is not None:
        from ovo_server.core.nats import team_session_events_subject

        await bus.publish_event(
            team_session_events_subject(str(team_id), str(session_id)),
            {
                "type": "session.rewound",
                "team_id": str(team_id),
                "session_id": str(session_id),
                "rewound_to_message_id": str(target_id) if target_id is not None else None,
                "deleted_count": len(ids_to_delete),
                "active_thread_id": str(new_thread_id),
            },
        )
    return CommandResult(reply="↩️ 已回退上一轮对话。")


async def handle_channel_command(
    database: Database,
    *,
    team_id: uuid.UUID,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    channel_kind: str,
    text: str,
    bus: NatsBus | None = None,
    settings: Settings | None = None,
) -> CommandResult | None:
    """Handle slash commands or fresh pending-menu replies; None = normal chat."""
    parsed = parse_channel_command(text)

    if parsed is not None:
        if parsed.name == "new":
            return await _handle_new_topic_command(
                database,
                team_id=team_id,
                session_id=session_id,
                user_id=user_id,
                args=parsed.args,
                bus=bus,
            )
        if parsed.name == "compact":
            return await _handle_compact_command(
                database,
                team_id=team_id,
                session_id=session_id,
                user_id=user_id,
                args=parsed.args,
                bus=bus,
                settings=settings,
            )
        if parsed.name == "undo":
            return await _handle_undo_command(
                database,
                team_id=team_id,
                session_id=session_id,
                user_id=user_id,
                bus=bus,
                settings=settings,
            )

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
            return await _handle_pending_menu_text(
                db,
                member=member,
                user=user,
                pending=pending,
                team_id=team_id,
                channel_kind=channel_kind,
                text=text,
            )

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
            if level not in _VALID_EFFORT_INPUTS:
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
            return CommandResult(
                reply=(
                    "当前没有可用模型，请先在 Web「设置 → 模型」配置 API Key，"
                    "或加入已配置共享模型的组织。"
                )
            )

        if parsed.args:
            tokens = parsed.args.split()
            maybe_effort: str | None = None
            if len(tokens) >= 2 and tokens[-1].lower() in _VALID_EFFORT_INPUTS:
                maybe_effort = tokens[-1].lower()
                tokens = tokens[:-1]
            needle = " ".join(tokens).strip().lower()

            favorites, sources = _build_model_tree(candidates, active_team_id=team_id)
            if not maybe_effort:
                exact_sources = [
                    s
                    for s in sources
                    if s.source_label.lower() == needle
                    or (s.source_id == _PERSONAL_SOURCE_ID and needle == "personal")
                ]
                if len(exact_sources) == 1:
                    back_stack = (
                        [{"level": "root"}] if (favorites or len(sources) > 1) else []
                    )
                    res = _enter_source_menu(
                        member,
                        user,
                        candidates,
                        exact_sources[0],
                        back_stack=back_stack,
                        channel_kind=channel_kind,
                    )
                    await db.commit()
                    return res

            matched = _filter_candidates(candidates, needle)
            if len(matched) == 1:
                chosen = matched[0]
                reply = _apply_model_pick(
                    member,
                    user,
                    _item_from_candidate(chosen),
                    variant=maybe_effort,
                )
                await db.commit()
                return CommandResult(reply=reply)
            if not matched:
                await db.commit()
                return CommandResult(
                    reply=f"未找到匹配 “{needle}” 的模型，发送 /models 查看列表。"
                )
            back_stack = [{"level": "root"}] if (favorites or len(sources) > 1) else []
            current_label = _current_model_label(member, user, candidates)
            res = _render_models_menu(
                member,
                matched,
                level="search",
                title=f"🔍 搜索 “{needle}”",
                page=0,
                back_stack=back_stack,
                current_label=current_label,
                channel_kind=channel_kind,
                query=needle,
            )
            await db.commit()
            return res

        res = _enter_entry_menu(
            member,
            user,
            candidates,
            active_team_id=team_id,
            channel_kind=channel_kind,
        )
        await db.commit()
        return res


async def handle_callback_action(
    database: Database,
    *,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    data: str,
    team_id: uuid.UUID | None = None,
    channel_kind: str = "",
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

        pending = member.pending_command if isinstance(member.pending_command, dict) else None
        if pending is None:
            await db.commit()
            return CommandResult(reply="菜单已过期，请重新发送 /models。")
        expires_at = pending.get("expires_at")
        if not isinstance(expires_at, (int, float)) or time.time() > float(expires_at):
            member.pending_command = None
            await db.commit()
            return CommandResult(reply="菜单已过期，请重新发送 /models。")

        if kind == "m":
            menu_kind = str(pending.get("kind") or "")
            menu_level = str(pending.get("level") or "")
            if menu_kind == "models_menu" and menu_level == "root":
                raw_opts = pending.get("fav_options")
            elif menu_kind == "models_menu":
                raw_opts = pending.get("model_options")
            else:
                raw_opts = pending.get("options")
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

        if kind == "src":
            src_opts = _pending_dict_list(pending, "source_options")
            try:
                idx = int(val)
            except ValueError:
                await db.commit()
                return CommandResult(reply="无效来源选项。")
            if not (0 <= idx < len(src_opts)):
                await db.commit()
                return CommandResult(reply="菜单已过期，请重新发送 /models。")
            candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
            _, sources = _build_model_tree(candidates, active_team_id=team_id)
            src = _find_source(sources, str(src_opts[idx].get("source_id") or ""))
            if src is None:
                member.pending_command = None
                await db.commit()
                return CommandResult(reply="来源列表已更新，请重新发送 /models。")
            res = _enter_source_menu(
                member,
                user,
                candidates,
                src,
                back_stack=[{"level": "root"}],
                channel_kind=channel_kind,
            )
            await db.commit()
            return res

        if kind == "prv":
            prv_opts = _pending_dict_list(pending, "provider_options")
            try:
                idx = int(val)
            except ValueError:
                await db.commit()
                return CommandResult(reply="无效提供商选项。")
            if not (0 <= idx < len(prv_opts)):
                await db.commit()
                return CommandResult(reply="菜单已过期，请重新发送 /models。")
            candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
            _, sources = _build_model_tree(candidates, active_team_id=team_id)
            src = _find_source(sources, str(prv_opts[idx].get("source_id") or ""))
            prv = (
                _find_provider(src, str(prv_opts[idx].get("provider_id") or ""))
                if src is not None
                else None
            )
            if src is None or prv is None:
                member.pending_command = None
                await db.commit()
                return CommandResult(reply="提供商列表已更新，请重新发送 /models。")
            back_stack = _get_back_stack(pending)
            next_back = [*back_stack, {"level": "providers", "source_id": src.source_id}]
            current_label = _current_model_label(member, user, candidates)
            res = _render_models_menu(
                member,
                list(prv.models),
                level="models",
                title=f"🔌 {prv.provider_label}（{src.source_label}）",
                page=0,
                back_stack=next_back,
                current_label=current_label,
                channel_kind=channel_kind,
                source_id=src.source_id,
                provider_id=prv.provider_id,
            )
            await db.commit()
            return res

        if kind == "pg":
            try:
                target_page = int(val)
            except ValueError:
                await db.commit()
                return CommandResult(reply="无效页码。")
            candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
            if not candidates:
                member.pending_command = None
                await db.commit()
                return CommandResult(
                    reply="当前没有可用模型，请先在 Web「设置 → 模型」配置 API Key。"
                )
            res = _render_frame(
                member,
                user,
                candidates,
                pending,
                back_stack=_get_back_stack(pending),
                active_team_id=team_id,
                channel_kind=channel_kind,
                page_override=target_page,
            )
            await db.commit()
            return res

        if kind == "bk":
            back_stack = _get_back_stack(pending)
            if not back_stack:
                member.pending_command = None
                await db.commit()
                return CommandResult(reply="已取消模型选择。重新发送 /models 查看列表。")
            candidates = await list_callable_models_for_user(db, team_id=team_id, user=user)
            if not candidates:
                member.pending_command = None
                await db.commit()
                return CommandResult(
                    reply="当前没有可用模型，请先在 Web「设置 → 模型」配置 API Key。"
                )
            prev_frame = back_stack.pop()
            res = _render_frame(
                member,
                user,
                candidates,
                prev_frame,
                back_stack=back_stack,
                active_team_id=team_id,
                channel_kind=channel_kind,
            )
            await db.commit()
            return res

        await db.commit()
        return CommandResult(reply="不支持的操作。")
