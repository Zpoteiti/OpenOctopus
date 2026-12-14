# `@OvO` 团队协作架构与 Phase 1 / Phase 2 演进设计

**状态：** 架构定稿（Unified Owner + ACL 统一模型），PR A（权限模型瘦身）与 PR B（Slice 4 双上下文 + 运行时叠加）实施中  
**日期：** 2026-12-12  
**代码基线：** `main` (`4957b45`)

---

## 1. 设计目标与产品定位

OpenOctopus 的长期定位是 **团队协作型 AI 助手（`@OvO`）**：团队不自建聊天软件，而是直接驻留在团队已有的 Discord / 钉钉等群聊与私聊中，同时通过 Web UI 提供 **Control Plane + Rich Workspace（控制台与富媒体工作台）**。

本架构采用 **Google Drive 风格的统一单 Owner + 成员 ACL 模型**（替代早先复杂的 `personal | shared`、`group_exposure`、`shared_access`、`allow_in_channels`、`available_in_member_dm`、`access_policy` 等多层策略）：

> **核心原则：每一轮 Turn 能用哪些资源和工具 = 由发言人（Invoker）自身对各资源的权限决定，与对话发生在私聊还是群聊无关。**

---

## 2. 核心抽象：资源层 × 统一 ACL × 会话层 × 发言人（Invoker）

```text
1. 资源层与唯一 Owner + 统一 ACL
   ├── 个人系统目录（users/{user_id}/ 下的 SOUL.md / MEMORY.md / HEARTBEAT.md）
   │     └── 严格私有，不对外授权、不注入群聊
   ├── Device（每台设备有唯一非空 owner = user_id）
   │     ├── device_grants(device_id, subject_kind = user|channel, subject_id, role = viewer|editor)
   │     └── Device MCP：由 owner 或 editor 维护在设备上，对 owner/editor 可用，viewer 禁用
   ├── Workspace（workspaces 表里的共享工作区 / 云盘，每库有唯一非空 owner_id）
   │     └── workspace_grants(workspace_id, subject_kind = user|channel, subject_id, role = viewer|editor)
   └── Server MCP
         ├── Org Bot（Discord / 钉钉全局各 1 个团队机器人）
         ├── Personal Server MCP（ownership = personal）：始终只对本人在其有权激活的回合可用
         └── Shared Server MCP（ownership = shared）：mcp_connection_grants(connection_id, subject_kind = user|channel, subject_id)，二元可用（Admin 默认全部可用）

2. 会话层（Session）
   ├── personal：Web 私聊 / 外部 IM 私聊（DM）——归属单个 User
   └── channel：外部 IM 群聊 / 频道 / Thread——归属频道，全体已绑定成员严格共享同一上下文与摘要压缩

3. 发言层（每一轮 Turn 的 Invoker）
   └── 经平台身份绑定识别当前发言人 `invoker_user_id`
```

### 2.1 统一角色权限矩阵

对任意 `Device` 或 `Workspace`，任意用户在任意上下文的生效角色为：

> `effective_role = max(direct_user_role, 所属所有群的 channel_grant_role)`  （`owner > editor > viewer > none`）

同一套角色在群聊、DM 与 Web 中完全生效，不再单独区分 `available_in_member_dm` 或 `access_policy`。

| 角色 | Workspace 权限 | Device 权限 | 管理操作（配置 / 邀请移人 / 转让 / 删除 / 挂群） |
| :--- | :--- | :--- | :--- |
| **`owner`** | 全部读写（读/写/改/删/上传/Skills） | 全部内置工具 + Shell + Device MCP（受设备自身 `restrict_to_workspace` 约束） | 全部允许 |
| **`editor`** | 全部读写（读/写/改/删/上传/Skills） | 全部内置工具 + Shell + 读写 Device MCP | 禁止 |
| **`viewer`** | 只读（`read_file`/`list_dir`/`find_files`/`grep`/`message` 读文件/`file_transfer` 仅来源/读 Skills） | 仅只读内置文件工具（`read_file`/`list_dir`/`find_files`/`grep`/`message` 读文件/`file_transfer` 仅来源），**强制锁定在 `workspace_path` 内**，**禁用全部写入/Shell/Device MCP** | 禁止 |

### 2.2 所有权流转与群挂载简化

- **所有权转让**：`owner` 可在 `Device` / `Workspace` 上将所有权手动转让给任意直接 `editor`（原 `owner` 自动降级为 `editor`）。
- **用户删除**：删除账号前，对其作为 `owner` 的每台 `Device` 和每个 `Workspace`，若存在直接 `user` `editor` 则自动转让给最早加入的一位 `editor`；若无 `editor` 则自动随账号删除回收。
- **群（`ChannelBinding`）作为一等授权对象**：`subject_kind = 'channel'` 直接把 `Device` / `Workspace` / `Shared MCP` 授权给某群组的所有已绑定成员（`channel_memberships`）；`ChannelBinding` 本身仅额外维护 `default_workspace_id`（决定该群默认相对路径 `foo.txt` 落到哪个工作区）。
- **同名设备消歧**：若某用户可见多台同名设备，自己名下的设备独占原名（如 `laptop`），他人分享的冲突设备自动追加短 ID 后缀（如 `laptop@a1b2c3d4`）。

### 2.3 双上下文 Session 与安全控制（Slice 4 / PR B）

- **严格共享的群聊上下文**：同一个群聊只维护 1 个共享的 `AgentContext`（历史对话、上下文窗口和摘要压缩对所有群成员一致，最大化 KV Cache 命中），不按发言人切分模型上下文。
- **不同 Invoker 不合批**：同一群聊中连续来自不同 `invoker_user_id` 的待处理消息绝不合并进同一个 `TurnRun`，确保每轮的 `ToolContext` / Server MCP / Device / Workspace 严格按当轮 Invoker 鉴权。
- **Session 级私人资源开关**：在会话层按 `(session_id, user_id)` 提供「在此群允许使用我的个人设备与个人 Server MCP」开关（可在 Web UI 查看该只读会话时配置），兼顾家庭群与工作群的不同安全边界。
- **Memory / Dream / Cron / Heartbeat**：群聊仅读写 `channel` 级记忆，个人 `MEMORY.md` 绝不注入群聊，群聊记录绝不写入个人 Dream；支持绑定到 `ChannelBinding` 的团队级 Cron 与 Heartbeat。

---

## 3. 团队 Bot、零抄码绑定与 `strict` 未绑定策略

1. **Org-Level Bot（1 Bot / Platform）**：Discord / 钉钉配置为系统级单例（管理员在 `/channels` 管理），全队共用 `@OvO`。
2. **极简身份绑定**：支持 **OAuth 一键登录/绑定** 与 **5 分钟一次性 Claim Link**（Discord 公共群组永不公屏暴露原始 Claim Token）。
3. **单一 `strict` 未绑定策略**：未绑定账号的成员 `@OvO` 时**不调用 LLM**，仅发送限流后的私聊/OAuth 绑定引导；普通群聊发言可作为 `[display_name (unlinked)]` 只读群上下文，并明确标记为不可信第三方内容。

---

## 4. Phase 2：上下文效率与团队复用能力

1. **MCP 工具渐进式披露（`> 10` 阈值 + `search_mcp_tools`/`load_mcp_tools` + `session_loaded_mcp_tools`）**。
2. **团队共享 Skills（`Workspace` 内的 `/<workspace_name>@<suffix>/skills/<skill_name>/SKILL.md`）**。

---

## 5. 演进交付记录

| PR / Slice | 范围 | 状态 |
| :--- | :--- | :--- |
| **Slice 1 (`feat/ovo-spec-and-phase2`)** | 架构文档、共享 Skills、DBOS 可重放 MCP 渐进式披露 | 已合入 `main` (PR #29) |
| **Slice 2 (`feat/ovo-shared-devices-and-exposure`)** | 早期共享设备与暴露策略 | 已合入 `main` (PR #30) |
| **Slice 3 (`feat/ovo-org-bots-identity-bindings`)** | Org-level 单 Bot、OAuth / Claim Link 身份绑定、`strict` 门禁、`ChannelBinding` + `ChannelMembership` | 已合入 `main` (PR #31) |
| **PR A (`refactor/unified-owner-acl`)** | **统一单 Owner + User/Channel ACL 模型瘦身**（清理 `scope`/`group_exposure`/`shared_access`/`allow_in_channels`/`access_policy`/`available_in_member_dm`） | 已合入 `main` (PR #32) |
| **PR B / Slice 4 (`feat/ovo-channel-sessions-runtime-memory`)** | **双上下文共享群聊 Session + Invoker 隔离合批 + 运行时权限与 Session 开关 + Channel Memory / Dream / Cron / Heartbeat** | 已实现（待 PR 合并） |
