# OpenOctopus Frontend API Reference

> 面向前端设计与交互重构的完整接口速查表（与 [`docs/API.yaml`](./API.yaml) 及当前 `main` 运行时 100% 同步）。
> 机器可读契约见 [`docs/API.yaml`](./API.yaml)，自动生成的 TypeScript 类型见 [`frontend/src/api/openapi.d.ts`](../frontend/src/api/openapi.d.ts)。

---

## 0. 全局约定

- **认证方式**：
  - 浏览器默认使用 HttpOnly Cookie `openoctopus_session`（`POST /api/auth/login`、`POST /api/auth/register`、`POST /api/identities/claim/register` 与 OAuth Callback 自动下发），也支持 `Authorization: Bearer <jwt>`。
  - 脚本与 `ovo` CLI 使用个人访问令牌 `Authorization: Bearer ovo_pat_...`（`GET/POST /api/tokens` 创建与撤销，raw token 仅创建时返回一次）。PAT 按签发 scope（`read`/`chat`/`manage_personal`/`admin`）鉴权；JWT 会话默认拥有账号全部权限。
- **角色与权限字段**（后端统一返回，前端直接用于门禁显隐）：
  - `user.is_admin`: 组织级管理员（可管理全局模型配置、组织级 Bot、Channel Bindings、共享 Server MCP 安装与授权、删除/管理共享群聊会话、编辑频道记忆）。
  - 资源 ACL 统一单 Owner 模型（Devices & Workspaces）：`role: "owner" | "editor" | "viewer"`、`can_manage: boolean`（仅 `owner` 可管理成员授权、转交所有权、删除资源）。
  - 共享群聊会话：`session.scope: "personal" | "channel"`、`session.can_manage: boolean`、`session.allow_personal_resources: boolean`。
- **统一错误信封**：`{ "code": "<error_code>", "message": "<human_message>" }`。
- **健康检查**：`GET /health`。

---

## 1. 认证、账号与外部身份绑定（Auth / Account / Claim Link）

| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/auth/register` | 公开 | 注册账号（可选 `admin_token` 授予管理员），设置会话 Cookie 并返回 `{ jwt, user }` |
| `POST` | `/api/auth/login` | 公开 | 邮箱密码登录，设置会话 Cookie 并返回 `{ jwt, user }` |
| `POST` | `/api/auth/logout` | 已登录 | 清除会话 Cookie |
| `GET` | `/api/me` | 已登录 | 获取当前用户信息（`id, name, email, is_admin, timezone, created_at`） |
| `PATCH` | `/api/me` | 已登录 | 修改昵称、时区或密码 |
| `DELETE` | `/api/me` | 已登录 | 注销当前账号（最后一个管理员不可删除） |
| `GET` | `/api/me/identities` | 已登录 | 查看已关联的 Discord / Telegram / Slack 身份列表（含 `dm_chat_id`） |
| `DELETE` | `/api/me/identities/{platform}` | 已登录 | 解绑指定平台身份 |
| `GET` | `/api/channels/{platform}/oauth/start?redirect_path=/account` | 公开/已登录 | 发起 Discord / Slack 一键 OAuth 登录或绑定（302 跳转） |
| `GET` | `/api/channels/{platform}/oauth/callback` | 公开 | OAuth 回调，完成登录/绑定后跳回前端页面 |
| `GET` | `/api/identities/claim?token=...` | 公开 | 校验 5 分钟绑定链接（`/link?token=...` 页面用），返回平台与展示名（过期返回 `410`） |
| `POST` | `/api/identities/claim` | 已登录 | 将绑定链接关联到当前已登录账号 |
| `POST` | `/api/identities/claim/register` | 公开 | 一键注册新账号并原子完成平台身份绑定（201 + 设置 Cookie） |
| `GET` | `/api/tokens` | 已登录（PAT 需 `manage_personal`） | 列出当前用户的 PAT（脱敏：`token_prefix`、scopes、状态、最后使用时间） |
| `POST` | `/api/tokens` | 已登录（PAT 需 `manage_personal`） | 创建 PAT（名称 ≤80、scopes、可选 `expires_in_days` 1-365）；`raw_token` 仅本次返回 |
| `DELETE` | `/api/tokens/{token_id}` | 已登录（PAT 需 `manage_personal`） | 立即撤销（`revoked_at=now()`；跨用户/不存在返回 404） |
| `GET` | `/api/audit/self?limit&offset&all_users` | 已登录（PAT 需 `read`） | 分页查询自管理审计日志；管理员可 `all_users=true` 查全局 |

---

## 2. 会话列表与聊天（Sessions & Streaming Chat）

| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/sessions?limit=50&offset=0` | 已登录 | 列出个人会话 + 可见的共享群聊会话（含 `scope`, `user_id`, `channel_binding_id`, `parent_session_id`, `channel`, `title`, `unread`, `cancel_requested`, `can_manage`, `allow_personal_resources`） |
| `GET` | `/api/sessions/{session_id}/messages?before=&after=&limit=50` | 个人 Owner / 群成员 / 管理员 | 拉取会话消息历史、排队中的 `pending_messages`、`status`（`idle\|running\|failed\|abandoned`）、`active_turn_id`、`active_delegate_count`、`has_more_before` |
| `POST` | `/api/sessions/{session_id}/messages` | 个人 Web 会话 Owner | 发送消息并打开 `application/x-ndjson` 流式响应（支持 `content`、`attachments`、`effort`） |
| `PATCH` | `/api/sessions/{session_id}` | `can_manage=true` | 修改 `title` 或提交 `read_through_message_id`（已读游标） |
| `DELETE` | `/api/sessions/{session_id}` | `can_manage=true` | 硬删除会话及其历史（自动中断运行中的 Turn） |
| `POST` | `/api/sessions/{session_id}/cancel` | `can_manage=true` | 在下一个安全边界停止运行中的 Turn 或后台子代理（返回 `{ cancel_requested }`） |
| `PUT` | `/api/sessions/{session_id}/settings` | 群会话可见用户 | 更新**当前用户自己**在该共享群聊会话中的设置：`{ "allow_personal_resources": boolean }`（默认 `false`） |

### 流式 NDJSON 事件类型（`POST /api/sessions/{session_id}/messages`）
- `message_accepted` (`message_id`, `disposition`: `started` | `queued`, `created_session`)
- `turn_started` (`turn_id`, `message_ids`)
- `token_delta` (`turn_id`, `channel`: `text` | `thinking`, `text`)
- `tool_progress` (`turn_id`, `kind`: `tool_started` | `tool_finished`, `tool_call_id`, `tool_name`)
- `message_persisted` (`turn_id`, `message`)
- `turn_finished` (`turn_id`, `status`: `completed` | `failed` | `cancelled` | `abandoned`, `final_message_id`)
- `session_deleted` / `stream_replaced` / `keepalive`

### 前端聊天页交互要点
- **个人 Web 会话**：可发送消息、上传附件（本地上传 / Server Workspace / 在线设备文件）、选思考强度（`off|low|medium|high|xhigh|max`）、重命名/删除/停止。
- **外部 DM 会话（`scope="personal"`, `channel!="web"`）**：浏览器只读；Owner 可重命名/删除/停止。
- **共享群聊会话（`scope="channel"`）**：浏览器只读；顶部或横幅展示「允许 `@OvO` 在此群聊中访问我的个人资源」开关（调用 `PUT /settings`）；仅管理员（`can_manage=true`）显示重命名/删除/停止按钮。
- **子代理会话（`parent_session_id != null`）**：只读展示委托执行记录，引导回到父会话继续。

---

## 3. 渠道配置与群聊绑定（Org Channels & Channel Bindings）

### 3.1 组织级单 Bot 配置（Discord / Telegram / Slack）
| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/channels` | 已登录 | 查看 Discord / Telegram / Slack 组织级 Bot 状态、在线态、OAuth 是否已配置、`can_manage`（非管理员只读） |
| `PATCH` | `/api/channels/{channel}` | 管理员 | 配置/更新 Bot 凭据（`bot_token` / `client_id` + `client_secret`）与可选 OAuth 凭据（`oauth_client_id`, `oauth_client_secret`, `clear_oauth`） |
| `DELETE` | `/api/channels/{channel}` | 管理员 | 删除组织级 Bot 配置并停用适配器 |

### 3.2 群聊绑定、成员、频道记忆与频道 Dream
| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/channel-bindings` | 已登录 | 管理员看全部绑定；普通成员仅看自己所在的群绑定（含已授权的 `workspaces`、`devices`、`members`、`default_workspace_id`、`can_manage`） |
| `POST` | `/api/channel-bindings` | 管理员 | 绑定外部群/频道（`platform`, `chat_id`, `display_name`），自动回填既有群聊 Session |
| `GET` | `/api/channel-bindings/{binding_id}` | 群成员 / 管理员 | 查看单个群绑定详情 |
| `PATCH` | `/api/channel-bindings/{binding_id}` | 管理员 | 更新 `display_name` 或切换 `default_workspace_id`（必须已授权给本群） |
| `DELETE` | `/api/channel-bindings/{binding_id}` | 管理员 | 删除群绑定并清理对应频道授权与频道记忆 |
| `PUT` | `/api/channel-bindings/{binding_id}/members/{member_user_id}` | 管理员 | 手动将用户加入群成员列表（平时也会在群内 `@OvO` 时自动 `observed`） |
| `DELETE` | `/api/channel-bindings/{binding_id}/members/{member_user_id}` | 管理员 | 移除群成员 |
| `GET` | `/api/channel-bindings/{binding_id}/memory` | 群成员 / 管理员 | 列出频道记忆笔记路径 |
| `GET` | `/api/channel-bindings/{binding_id}/memory/{path}` | 群成员 / 管理员 | 读取频道记忆笔记（含 `version` 乐观锁） |
| `PUT` | `/api/channel-bindings/{binding_id}/memory/{path}` | 管理员 | 保存频道记忆笔记（`{ content, expected_version }`，冲突返回 `409`） |
| `DELETE` | `/api/channel-bindings/{binding_id}/memory/{path}?expected_version=...` | 管理员 | 删除频道记忆笔记 |
| `GET` | `/api/channel-bindings/{binding_id}/dream` | 群成员 / 管理员 | 查看频道 Dream 巩固历史 |
| `GET` | `/api/channel-bindings/{binding_id}/dream/{run_id}` | 群成员 / 管理员 | 查看单次频道 Dream 的 `before` / `after` diff |
| `POST` | `/api/channel-bindings/{binding_id}/dream/{run_id}/restore` | 管理员 | 一键回滚该次频道 Dream 对 `MEMORY.md` 的改动 |

---

## 4. 设备与权限共享（Devices & Device Grants）

| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/devices` | 已登录 | 列出所有可访问设备（自有 + 被用户/群授权），每项含 `id`, `name`, `owner_id`, `role` (`owner\|editor\|viewer`), `can_manage`, `can_edit_mcp`, `online`, `workspace_path`, `restrict_to_workspace`, `mcp_*` 统计 |
| `POST` | `/api/devices` | 已登录 | 创建设备并一次性返回明文配对 Token（供桌面托盘或 `openoctopus-client-headless` 使用） |
| `GET` | `/api/devices/{name}/config` | 可访问者 | 获取设备策略与 Device MCP 配置详情（非 Owner/Editor 不可修改） |
| `PATCH` | `/api/devices/{name}/config` | Owner（策略）/ Owner+Editor（MCP） | 更新工作目录、安全策略、环境变量白名单、Device MCP 服务配置与能力开关（带 `expected_config_revision` CAS） |
| `POST` | `/api/devices/{name}/regenerate-token` | Owner | 重置设备配对 Token（旧连接立即失效） |
| `POST` | `/api/devices/{name}/pairing-codes` | Owner | 生成 10 分钟内一次性有效配对码及 macOS/Linux/Windows 一键安装配对命令（不使现有 Token 失效，直到客户端完成兑换） |
| `POST` | `/api/devices/pair` | 无（凭一次性配对码） | 客户端使用一次性配对码兑换持久化 Device Token（兑换后该配对码立即作废，并轮换设备 Token） |
| `GET` | `/install.sh` | 无 | 托管的 macOS / Linux（有头桌面托盘优先，无头自动降级）一键安装与配对脚本 |
| `GET` | `/install.ps1` | 无 | 托管的 Windows PowerShell 一键安装与配对脚本 |
| `DELETE` | `/api/devices/{name}` | Owner | 删除设备 |
| `GET` | `/api/devices/{device_id}/grants` | 可访问者 | 查看该设备的 User / Channel 授权列表（`subject_kind: "user" \| "channel"`, `subject_id`, `subject_label`, `role: "viewer" \| "editor"`） |
| `PUT` | `/api/devices/{device_id}/grants` | Owner | 新增或更新 User / Channel 授权 |
| `DELETE` | `/api/devices/{device_id}/grants/{subject_kind}/{subject_id}` | Owner | 撤销授权 |
| `POST` | `/api/devices/{device_id}/transfer` | Owner | 将设备所有权转交给某位直接 User Editor（原 Owner 自动降为 Editor） |

---

## 5. 工作区与文件管理（Workspaces & Files）

### 5.1 Workspace 元数据与 ACL
| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/workspaces` | 已登录 | 列出个人空间 + 所有可访问共享空间（含 `quota_bytes`, `bytes_used`, `locked`, `role`, `can_manage`, `owner_id`） |
| `POST` | `/api/workspaces` | 已登录 | 创建共享 Workspace（创建者自动成为唯一 Owner） |
| `GET` | `/api/workspaces/{workspace_ref}` | 可访问者 | 获取指定 Workspace 详情（`workspace_ref` 形如 `name@suffix`） |
| `PATCH` | `/api/workspaces/{workspace_ref}` | Owner | 重命名共享 Workspace |
| `DELETE` | `/api/workspaces/{workspace_ref}` | Owner | 删除共享 Workspace 及其对象存储文件 |
| `GET` | `/api/workspaces/{workspace_ref}/grants` | 可访问者 | 查看该 Workspace 的 User / Channel 授权列表 |
| `PUT` | `/api/workspaces/{workspace_ref}/grants` | Owner | 新增或更新 User / Channel 授权（`viewer` / `editor`） |
| `DELETE` | `/api/workspaces/{workspace_ref}/grants/{subject_kind}/{subject_id}` | Owner | 撤销授权 |
| `POST` | `/api/workspaces/{workspace_ref}/transfer` | Owner | 将所有权转交给某位直接 User Editor |
| `GET` / `POST` / `DELETE` | `/api/workspaces/{workspace_ref}/members[/{member_user_id}]` | 兼容接口 | 按邮箱添加/查看/移除直接用户成员（底层已统一映射到 `WorkspaceGrant`） |

### 5.2 文件读写、搜索与跨端传输（Server Workspace & 在线 Device）
> 以下接口均支持 `?openoctopus_device=server|<device_name>` 路由到 Server 或任意在线已授权设备（`viewer` 仅允许只读操作）。

| Method | Path | 说明 |
| :--- | :--- | :--- |
| `GET` | `/api/workspace/list/{path}` | 列出目录（支持个人空间相对路径、`/name@suffix/...`、`/builtin/skills/`、设备路径） |
| `GET` | `/api/workspace/files/{path}` | 下载或预览文件（返回 `ETag`） |
| `PUT` | `/api/workspace/files/{path}` | 上传或保存文件（支持 `If-Match` / `If-None-Match: *` 乐观锁） |
| `PATCH` | `/api/workspace/files/{path}` | 局部文本编辑 |
| `DELETE` | `/api/workspace/files/{path}` | 删除文件 |
| `DELETE` | `/api/workspace/folders/{path}` | 删除目录 |
| `GET` | `/api/workspace/find-files` | 按名称/glob 检索文件 |
| `GET` | `/api/workspace/grep` | 内容全文正则搜索 |
| `POST` | `/api/workspace/patch` | 多文件批量补丁（支持 `dry_run`） |
| `POST` | `/api/workspace/transfer` | Server ↔ Device 或 Device ↔ Device 文件/目录复制或移动 |

### 5.3 Skills 管理（Plugins & Skills 中心专用轻量接口）
> 底层仍读写个人/共享 Workspace 的 `skills/<name>/SKILL.md`，与聊天运行时共享同一份文件，零数据迁移。内置 Skills 只读。

| Method | Path | 说明 |
| :--- | :--- | :--- |
| `GET` | `/api/skills` | 列出内置、个人与可访问共享 Workspace 的 Skills（含 `origin`、`group`、`always_on`、`editable`） |
| `GET` | `/api/skills/{name}?workspace_ref=name@suffix` | 读取单个 SKILL.md 全文（含 frontmatter）；省略 `workspace_ref` 读取个人/内置 Skill |
| `PUT` | `/api/skills/{name}` | 表单化新建或更新 Skill（`description`、可选 `group`、`always_on`、`body`；可选 `workspace_ref` 写入共享 Workspace） |
| `DELETE` | `/api/skills/{name}?workspace_ref=name@suffix` | 删除个人/共享 Skill 文件夹；内置 Skill 返回 `400 workspace_blocked_path` |

---

## 6. 个人记忆（Personal Memory）

| Method | Path | 说明 |
| :--- | :--- | :--- |
| `GET` | `/api/memory?offset=0&limit=100` | 列出当前用户的个人记忆笔记路径（如 `MEMORY.md` 及子笔记） |
| `GET` | `/api/memory/{path}` | 读取单篇笔记内容与 `version` |
| `PUT` | `/api/memory/{path}` | 保存笔记（`{ content, expected_version }`，乐观锁冲突返回 `409`） |
| `DELETE` | `/api/memory/{path}?expected_version=...` | 删除笔记 |

---

## 7. Server MCP 连接与授权（Connections）

| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/mcp/connections` | 已登录 | 列出所有对当前用户可见的 Server MCP 连接（含 `ownership: "personal" \| "shared"`, `auth`, `status`, `tools_count` 等） |
| `POST` | `/api/mcp/connections` | 管理员 | 安装新的 Server MCP 连接（`stdio` / `streamable_http` / `sse`） |
| `GET` | `/api/mcp/connections/{connection_id}` | 可见用户 | 查看连接详情与状态 |
| `PUT` | `/api/mcp/connections/{connection_id}` | 管理员 | 修改连接配置 |
| `DELETE` | `/api/mcp/connections/{connection_id}` | 管理员 | 删除连接 |
| `PUT` | `/api/mcp/connections/{connection_id}/credentials` | 个人(本人) / 共享(管理员) | 保存静态凭据 |
| `POST` | `/api/mcp/connections/{connection_id}/authorize` | 个人(本人) / 共享(管理员) | 启动 OAuth / PKCE 授权流 |
| `DELETE` | `/api/mcp/connections/{connection_id}/authorization` | 个人(本人) / 共享(管理员) | 取消进行中的授权 |
| `POST` | `/api/mcp/connections/{connection_id}/check` | 个人(本人) / 共享(管理员) | 主动连通性检测并刷新工具目录 |
| `POST` | `/api/mcp/connections/{connection_id}/disconnect` | 个人(本人) / 共享(管理员) | 断开并撤销凭据 |
| `GET` | `/api/mcp/connections/{connection_id}/grants` | 管理员 | 查看 Shared Server MCP 的 User / Channel 授权列表 |
| `PUT` | `/api/mcp/connections/{connection_id}/grants` | 管理员 | 授权给指定 User 或 Channel |
| `DELETE` | `/api/mcp/connections/{connection_id}/grants/{subject_kind}/{subject_id}` | 管理员 | 撤销授权 |
| `GET` / `POST` | `/api/mcp/authorizations/{attempt_id}[/reply]` | 发起人 | MCP 运行时交互式浏览器授权确认 |
| `GET` | `/api/mcp/oauth/callback` | 公开 | MCP OAuth 回调 |

---

## 8. 自动化（Cron & Personal Dream）

| Method | Path | 说明 |
| :--- | :--- | :--- |
| `GET` | `/api/cron?limit=50&offset=0` | 列出当前用户的个人定时任务（关联 `session_id` 可跳转查看执行记录） |
| `POST` | `/api/cron` | 创建定时任务（`every_seconds` / `cron_expr` / `at` 三选一，含 `tz`） |
| `GET` | `/api/cron/{job_id}` | 查看单个定时任务详情 |
| `PATCH` | `/api/cron/{job_id}` | 修改名称、提示词或调度时间 |
| `DELETE` | `/api/cron/{job_id}` | 删除任务（保留历史会话） |
| `GET` | `/api/dream?limit=50&offset=0` | 查看个人 Dream 巩固记录、LLM 可用状态（`available`）与下次运行时间 |
| `GET` | `/api/dream/{run_id}` | 查看单次 Dream 的 `before` / `after` 变更详情 |
| `POST` | `/api/dream/{run_id}/restore` | 回滚某次 Dream 更新 |

---

## 9. 系统管理（Admin Settings）

| Method | Path | 权限 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/admin/config` | 管理员 | 获取全局配置（LLM Provider、默认 `SOUL.md`、个人/共享空间配额、Server `web_fetch` SSRF 策略） |
| `PATCH` | `/api/admin/config` | 管理员 | 更新上述全局配置（LLM 保存前自动校验 `/v1/models`） |
| `GET` | `/api/admin/users` | 管理员 | 列出组织内全部成员（也可用于共享/群成员选择器） |
| `DELETE` | `/api/admin/users/{user_id}` | 管理员 | 删除用户账号 |
