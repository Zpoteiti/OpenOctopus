# `@OvO` 团队协作架构与 Phase 1 / Phase 2 演进设计

**状态：** 架构定稿，按 4 个增量 Slice 推进实施（当前阶段：Slice 1）  
**日期：** 2026-12-11  
**代码基线：** `main` (`eeedd7a`)

---

## 1. 设计目标与产品定位

OpenOctopus 的长期定位是 **团队协作型 AI 助手（`@OvO`）**：团队不自建聊天软件，而是直接驻留在团队已有的 Discord / 钉钉等群聊与私聊中，同时通过 Web UI 提供 **Control Plane + Rich Workspace（控制台与富媒体工作台）**。

早期架构将「Bot 接入身份」「对话 Session」「Device 设备」「Workspace」「Memory/Dream」全部强绑定在单个 `user_id` 上，导致每名成员都需要自建 Bot，群聊上下文割裂。本设计在保持“早期不引入 Alembic 数据库迁移包袱、可快速重构”的前提下，将上述核心概念解耦为 **团队共享资源 + 个人资源 + 按发言人（Invoker）动态叠加** 的统一模型。

---

## 2. 核心抽象：资源层 × 会话层 × 发言人（Invoker）

```text
1. 资源层
   ├── 个人资源（owner = User）
   │     ├── Personal Workspace（/{user_id}/...）
   │     ├── Personal Device（个人电脑，可配置群聊暴露策略）
   │     └── Personal MCP Grant（个人 OAuth / 静态凭据，可配置群聊可用开关）
   └── 团队 / 共享资源（owner = Team / Deployment）
         ├── Org Bot（Discord / 钉钉全局各 1 个团队机器人）
         ├── Shared Workspace（/{name}@{suffix}/...，可 1 对 N 挂载到群/频道或勾选带入成员 DM）
         ├── Shared Device（团队共享服务器，如 headless Linux，支持 all_users | bound_channels_only）
         └── Shared MCP（团队 Service Account）

2. 会话层（Session）
   ├── personal：Web 私聊 / 外部 IM 私聊（DM）——归属单个 User
   └── channel：外部 IM 群聊 / 频道 / Thread——归属频道（多人共享同一段对话历史）

3. 发言层（每一轮 Turn 的 Invoker）
   └── 经平台身份绑定识别当前发言人 `invoker_user_id`
```

### 2.1 统一资源叠加公式（每一轮 Turn）

在任意 **`channel` 群聊回合**中：

> **本轮可用资源 = `群/频道挂载的团队共享资源` ∪ `当前发言人（Invoker）允许在群聊使用的个人资源`**

- **Personal Session（私聊 / Web）**：`Invoker` 自己的个人 Workspace、个人 Device、全员共享 `shared` Device、**以及所加入群聊挂载且开启了「对群成员 DM 可用 (`available_in_member_dm = true`)」的 Shared Workspace 与 Shared Device**、个人与团队 MCP Grant、个人 Memory。
- **Channel Session（群聊）**：
  - **上下文历史**：群内所有人共享同一段 `channel` 会话历史；不同 `invoker_user_id` 的连续待处理消息**不合并到同一个 `TurnRun`**，防止工具/凭据越权串用。
  - **多资源绑定与 DM 继承（1-to-N Bindings）**：
    - 一个群聊可通过 `channel_workspace_bindings` 同时绑定**多个 Shared Workspace**（云盘，支持指定 `is_default` 主盘及各自 `channel_members` / `workspace_members_only` 权限，个人 Workspace 默认不暴露给群聊）；
    - 一个群聊可通过 `channel_device_bindings` 同时绑定**多个团队 Shared Device**（如研发群绑定的测试环境 Linux 服务器，`Device.shared_access = all_users | bound_channels_only`）；
    - 两类绑定均提供 **`available_in_member_dm` 开关**：勾选后，该群所有已绑定 OpenOctopus 账号且被记录在 `channel_memberships` 中的成员，在自己的私聊 DM / Web 对话中**自动可访问这些群绑定的团队 Workspace / Device**，无需管理员逐个添加成员。
  - **Device 叠加**：暴露全员共享 `shared` Device + 当前群绑定的 `shared` Device + 当前 `Invoker` 开启群聊权限的 `personal` Device（暴露策略分 `private` / `files_read` / `full`）。群聊中其他人的个人 Device 对当前回合完全不可见。
  - **MCP**：团队 `shared` Server MCP + 当前 `Invoker` 个人 Grant（支持按连接开关 `allow_in_channels`）+ 当前 `Invoker` 可见设备的 Device MCP。
  - **Memory / Dream**：群聊仅读写 `channel` 级记忆，**个人 `MEMORY.md` 绝不注入群聊，群聊记录也不写入个人 Dream**。

---

## 3. 团队 Bot、零抄码绑定与 `strict` 未绑定策略

1. **Org-Level Bot（1 Bot / Platform）**：
   - Discord / 钉钉配置从每用户一行改为系统级单例（管理员在 `/admin` 管理），全队只需把 `@OvO` 拉进群。
2. **极简身份绑定**：
   - **OAuth 一键登录/绑定**：用户点击链接后使用 Discord / 钉钉 OAuth 登录，未注册可自助创建账号或直接关联已有 OpenOctopus 账号。
   - **一次性 Claim Link 兜底**：Bot 在无 OAuth 或需补充关联时，通过仅本人可见消息（Ephemeral / 私聊）发送 5 分钟签名链接，点击确认即绑定 `(platform, platform_user_id)`。
3. **单一 `strict` 未绑定策略**：
   - 未绑定 OpenOctopus 账号的群成员在群里 `@OvO`：**不调用 LLM（零 Token 消耗、零工具风险）**，仅回复一条仅本人可见/私聊的一键绑定引导（含限流防刷）。
   - 其普通群聊发言在已绑定成员 `@OvO` 时仍可作为 `[display_name (unlinked)]` 只读群上下文，并明确标记为不可信第三方内容。

---

## 4. Phase 2：上下文效率与团队复用能力

### 4.1 MCP 工具渐进式披露（Progressive Disclosure）
- **自适应阈值（`10`）**：
  - 本轮可用 MCP 工具总数 `<= 10`：维持现有全量 Schema 直接注入，零额外往返。
  - 总数 `> 10`：进入渐进式披露模式：
    - System Prompt 仅注入紧凑目录索引（站点、连接名、工具名列表与已加载标记）；
    - 工具集仅默认暴露 `search_mcp_tools` 与 `load_mcp_tools` 两个内置发现工具及已加载的 MCP 工具完整 Schema；
    - 已加载工具持久化在 PostgreSQL `session_loaded_mcp_tools(session_id, invoker_user_id, tool_name)`，由 `@DBOS.step("oo.prepare_turn")` 确定性读取并在每步推理间刷新，保证 **DBOS 崩溃恢复与重放完全幂等确定**。

### 4.2 团队共享 Skills
- 支持在授权 Shared Workspace 的 `/<workspace_name>@<suffix>/skills/<skill_name>/SKILL.md` 存放团队共享 Skill。
- 复用与 Personal Skill 相同的 Frontmatter 校验、总字节/Token 上限与缓存失效机制，按 `("shared", workspace_id)` 隔离缓存，并在条件加载目录中以显式共享命名空间和绝对路径挂载。

---

## 5. 分阶段交付路线（Slices）

| Slice | 范围 | 核心交付 |
| :--- | :--- | :--- |
| **Slice 1** | **架构设计文档 + Phase 2 能力** | 本设计文档；团队共享 Skills（`workspace/skills` + `chat/prompt` + `chat/skills`）；DBOS 可重放的 MCP 渐进式披露（`>10` 阈值 + `search_mcp_tools`/`load_mcp_tools` + `session_loaded_mcp_tools`） |
| **Slice 2** | **团队共享设备与群聊暴露控制** | `Device` 支持 `scope = personal \| shared`、`group_exposure = private \| files_read \| full`、`shared_access = all_users \| bound_channels_only`、`DeviceRegistry` 共享设备调度、Personal MCP `allow_in_channels` 开关、管理员/个人设备与 MCP API + UI |
| **Slice 3** | **Org Bot + 极简身份绑定 + 多资源频道挂载** | 全局单 Bot 改造（`DiscordConfig`/`DingTalkConfig` 去 `user_id`）、`UserPlatformIdentity` + OAuth / Claim Link 绑定 API、`channel_workspace_bindings` / `channel_device_bindings` 多对多挂载（含 `available_in_member_dm`）+ `channel_memberships`、`strict` 未绑定门禁 |
| **Slice 4** | **双上下文 Session + 运行时叠加 + 团队自动化** | `Session(scope = personal \| channel)`、`PendingMessage/Message/TurnRun` 携带 `invoker_user_id`、不同 Invoker 禁止合批、`Shared ∪ Invoker Personal ∪ 群绑定(DM继承)` 工具/设备/Workspace/MCP 叠加、Channel Memory/Dream 隔离、Channel 级 Cron/Heartbeat |
