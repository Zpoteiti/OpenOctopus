# 依赖升级与 MCP 连接管理

状态：范围已获确认，开始实施；目标版本与连接管理尚待验证。
日期：2026-10-12。
基线：`refactor-tray-client`，`c13d9fd76d83e9f60b5f42bdb51f2d4124173ed7`。
工作分支：`codex/mcp-connections`，从上述基线派生。

## 1. 目标与实施边界

先形成可复现、经过回归的依赖基线，再交付 MCP 的添加、授权、检查、启停、重新登录与删除流程。两阶段分别提交，依赖阶段通过后开始连接管理。

本轮的默认选择：

- Server MCP 由管理员安装，默认“每位用户分别授权”；共享服务账号必须由管理员明确配置。普通用户可以给已安装的个人授权型连接登录，不获得在 Server 上任意执行命令或配置目标地址的权限。
- Device MCP 由设备所有者管理，OAuth 登录在该设备完成。
- 首版实现标准浏览器 OAuth、预注册应用及已有静态凭据方式；用真实服务确定进一步的企业认证需求。
- 前端交付连接管理页面和授权交互，沿用当前 React 应用；整体 WebUI 重设计是后续独立迭代。
- 直接更新开发 schema、设备协议和内部 IPC；不编写旧数据库迁移或新旧 OO 客户端兼容层。开发数据重建使用隔离测试库，不在实施时自行清空现有开发数据。
- PR #26 和本轮分支保持未合并到 `main`。Windows/macOS 的原生 CI 与真实桌面验收分别记录。

## 2. 已核对的现状

| 位置 | 当前行为及本轮影响 |
| --- | --- |
| `server/pyproject.toml`、`client/pyproject.toml` | 固定核心 SDK，其余大量依赖使用范围；Python 项目没有依赖锁文件 |
| `frontend/package.json`、`package-lock.json` | 已有 npm 锁文件；升级依赖时保留现有业务流程 |
| `server/.../api/admin/server_mcp.py`、`services/devices.py` | 候选 MCP 配置须在线验证、发现能力后才能提交；无法保存等待用户授权的连接 |
| Server/Client 的 `mcp/models.py`、`mcp/transport.py` | stdio 使用 env，远程使用 headers；没有 OO 管理的 OAuth 授权记录 |
| `server/.../mcp/supervisor.py` | 运行实例按用户、会话、MCP 名称隔离；空闲最多保留 600 秒，容量和清理有边界 |
| `client/.../gui/credentials.py` | GUI 使用固定的系统凭据后端保存 OO 设备 Token |
| `client/.../core_channel.py` | GUI/Core 私有管道目前只传启动、停止与生命周期状态，缺少授权交互消息 |
| `server/.../chat/durable_tools.py` | 为 Harness 工具添加持久执行包装；上游升级后需验证是否仍有必要 |

以上是现有代码行为。下文是本轮实现及验收合同。

## 3. 阶段 A：升级与锁定依赖

2026-10-12 查询得到的主要目标如下。当前版本来自本机 `oo` 环境及项目约束，目标来自官方发布信息；“已发布”不代表“本项目已兼容”。

| 依赖 | 当前版本 | 本轮候选目标 |
| --- | --- | --- |
| Pydantic AI Harness | 0.54.0 | 0.55.0 |
| Pydantic AI Slim | 2.54.0 | 2.55.0，与 Harness 配套 |
| Pydantic | 2.13.4 | 2.14.1 |
| FastMCP Slim | 3.4.7 | 4.1.0 |
| MCP Python SDK | 1.26.0 | 2.3.0 |
| DBOS | 3.2.0 | 3.2.0，查询时已是最新 |
| HTTPX2 | 2.13.1 | 2.13.1，查询时已是最新 |
| Anthropic SDK | 1.11.0 | 1.13.0 |
| TypeSafe SDK | 0.7.2 | 0.7.4 |
| MarkItDown | 0.1.7 | 0.1.8 |
| FastAPI | 0.141.1 | 0.143.0 |
| SQLAlchemy | 2.0.51，项目限制 `<2.1` | 2.1.4，独立适配 query/result 类型变化 |

实施时逐项核对 Server、Client、Frontend 的直接依赖、开发依赖及构建工具，选择满足受支持平台约束的最新稳定版本。已有预发布依赖如 `dingtalk-stream` 单独核查；不把未发布或预发布版本当作稳定升级目标。最终版本及保留约束写入验收记录。

分三个提交组推进：

1. Harness/Pydantic AI、Provider、DBOS 相关依赖：验证流式输出、工具调用、上下文压缩、Memory、前后台子代理和进程重启恢复。
2. FastMCP/MCP：适配 HTTPX2、协议模型字段、原始 session API、异常类型和协议协商，验证 stdio、Streamable HTTP、SSE 的现有可用路径。
3. 其余后端、客户端、前端和构建依赖：SQLAlchemy 类型适配与各平台冻结包检查单独定位结果。

直接采用目标 SDK 的公开接口，不新增自制兼容桥。上游已覆盖的持久执行包装，在相同行为的回归测试通过后删除；不能仅凭 release note 删除 `DurableTools`。

Server/Client 分别增加 `uv.lock`，锁定直接和间接依赖，CI 与构建使用同一锁定结果；现有 pip 安装路径可消费由锁文件导出的依赖清单，导出结果不能另行手工维护。Frontend 继续使用 `package-lock.json`。在隔离环境验证，不原地升级用户现有 Conda 环境。

Intel macOS 的 `cryptography<49` 有 wheel/冻结包原因，只有同平台替代方案经过验证才能改变该约束。依赖下载经过已有代理仍明显缓慢时停止下载，请用户手动提供。

阶段 A 验收：现有 lint、类型检查、相关完整测试、OpenAPI 类型生成、浏览器回归、Server 镜像及原生客户端矩阵通过；真实设备的文件、转换、exec、MCP、传输与 SIGKILL 恢复通过。真实桌面交互仍另列，不以 CI 通过替代。

## 4. 阶段 B：连接、授权与运行实例

产品中的一条“连接”是持久配置；OAuth 授权和运行中的 MCP transport 各有自己的生命周期。

| 对象 | 归属与生命周期 |
| --- | --- |
| 连接定义 | 稳定 UUID、执行位置、名称、transport、地址/命令、认证方式、能力选择、启用状态及 revision |
| 授权/凭据 | 绑定连接、身份主体和认证目标；独立于聊天会话。Server 的主体为用户或明确的共享身份，Device 的主体为设备所有者 |
| 授权尝试 | 绑定发起用户、连接、目标设备及当前 revision；限时、一次性、可取消 |
| MCP 运行实例 | Server 继续按用户/会话/连接隔离，使用对应授权；Device 继续由现有 supervisor 管理 |

管理员创建的连接定义不自动赋予个人账号的访问权。每用户授权模式下，管理员自己的登录仅属于管理员本人。共享模式明确显示“使用共享账号”，只有管理员能更新凭据。

普通用户看自己的授权与可用工具；管理员看安装配置和汇总运行状态，不因此获得其他用户的令牌或个人能力目录。个人授权所得的目录按用户隔离，不能把管理员发现的目录投射为所有用户的权限。

同一授权可用于该用户的多个会话；令牌刷新按授权记录串行化，避免并发会话竞争轮换同一 refresh token。工具执行前仍检查归属、配置 revision、授权 revision 和冻结路由。

Server 继续保留容量限制、空闲回收、删除清理及现有能力命名优先级。新的协议若不提供远端会话状态，界面只描述本地客户端复用，不承诺远端状态持久化。

### 多用户隔离的硬性合同

以两位用户接入同一 Slack 类服务为例，A 的个人授权不得用于 B 的工具发现、资源读取、prompt 获取或工具执行。B 未授权时必须显示需要登录；不能借用管理员、共享账号或 A 的授权完成请求。

- 所有个人授权的读取、刷新、断开和状态查询都从已认证用户推导主体，不接受请求中的 user ID 作为授权依据。跨用户猜测连接、授权、会话或设备 ID 不返回另一人的状态、目录或结果。
- 凭据存储和刷新锁绑定连接 UUID、用户及授权目标；客户端注册信息中含秘密的部分也按相同边界保存。工具目录、资源、模板、prompts、错误、执行结果及持久任务恢复均须校验用户、会话和授权 revision，不能仅按连接名称缓存。
- OAuth state 绑定发起用户及其浏览器会话。回调校验一次性 state、PKCE、当前身份、连接和授权 revision；用户切换、过期、取消和迟到回调不得把 A 的授权写给 B。
- 管理员可以管理安装定义、停用连接和查看汇总运行状态；这些权限不包含使用其他用户的个人授权或读取其个人能力目录。共享模式只使用单独配置的共享服务账号，切换模式清理原运行实例及目录并要求重新配置对应凭据。
- Device 操作始终校验设备所有者。设备变更归属或删除、用户注销/切换后，旧授权交互及旧前端缓存不能继续生效。
- 安全回归使用同一个真实测试 MCP endpoint、两个不同用户和两套独有消息/工具，覆盖并发发现、调用、刷新、重新登录、删除、重启恢复及伪造 ID/state。断言 B 从未使用 A 的 token 发出上游请求，也从未收到 A 的消息；拒绝必须发生在上游调用之前。

## 5. 用户流程与状态

添加连接时只校验配置结构、操作权限和目标约束，允许尚未授权或设备暂时离线的连接保存。连接默认未启用；完成检查和能力选择后可以启用。

正常流程：添加连接 → 登录或填写凭据 → 检查并发现能力 → 选择能力 → 启用。

列表提供逐连接的编辑、检查、登录/重新登录、启用/停用、断开授权和删除操作。编辑秘密字段使用“保持现有值、替换、清除”语义，不把脱敏占位符作为真实凭据提交。

状态分为独立维度，避免一个 `connected` 布尔值承担所有含义：

- 启用状态：启用 / 停用。
- 授权状态：无需授权 / 需要登录 / 授权中 / 已授权；可正常刷新的短期 access token 到期不直接显示为授权失效。
- 可用状态：未检查 / 检查中 / 可使用 / 不可用 / 设备离线，并显示最近检查时间和可操作的错误原因。

“可使用”表示最近验证的能力和授权可用；按需建立 transport 或空闲回收不会使它变成错误的“断开连接”。

启用且当前可用的连接才投射为模型工具。某个连接需要授权或检查失败时，其他可用连接和普通聊天可以继续；界面和模型得到简短、经过清理的不可用原因，不把登录 URL、认证参数、凭据或第三方原始错误写入模型上下文。

这是对当前“任一配置 MCP 准备失败则整个工具模型请求失败”的显式行为修改。缺失的能力不得自动改路由到同名连接。动态目录仍在模型请求边界更新。

授权完成后更新能力与可用状态。已经失败或结果不明的业务工具调用不能自动重放；用户重新发起任务时使用新授权。

## 6. 首版认证范围与交互位置

支持无认证、静态 HTTP headers/API Key、stdio env，以及 HTTP OAuth Authorization Code + PKCE。OAuth 支持协议发现、SDK 支持的客户端身份机制和预注册 `client_id`/必要的 `client_secret`；提供 scopes 设置，不把动态注册视为必需条件。

企业 IdP 后面的标准浏览器登录可通过同一流程完成。专用 token exchange、M2M `client_credentials`、mTLS、Kerberos 及任意自定义认证脚本，等具体服务需求确定后再扩展。

### Server 上的 OAuth

用户在 WebUI 发起授权，由 OO Server 创建尝试，浏览器访问提供方，再回到部署的 OO HTTPS 回调地址。回调 origin 由部署配置确定，不信任任意请求 Host；开发测试使用明确登记的本地回调。

Server 加密存储的一次性授权记录绑定发起用户、浏览器会话、连接及 revision；PKCE verifier 仅保留在 SDK 的内存流程中，进程重启使未完成授权失效。回调不得通过前端传入的 user ID 选择授权归属。身份校验、issuer/resource 绑定及元数据发现优先复用 SDK 的标准实现。发现与令牌请求遵守相应执行位置的网络策略和 TLS 校验；凭据只发送给该授权绑定的目标。

浏览器不会在服务器机器上启动。Server 的 OAuth Token、refresh token、应用 secret 和授权中敏感字段加密保存；加密密钥独立于数据库，由部署配置提供。现有 WebUI 配置的静态 headers/env（包括下发给设备的值）也使用该加密存储。页面只取得必要的状态与显示信息。

### Device 上的 OAuth

WebUI 的操作发送给归属设备，Core 负责 OAuth 协议与本机 loopback 回调，GUI 负责在该设备打开浏览器和展示授权交互。手机上打开 WebUI 时，明确提示“在设备 X 完成登录”。设备离线时不启动授权尝试。

系统凭据后端提取为不依赖 Qt 的公共模块。GUI 继续持有 OO 设备 Token；Core 管理该设备的 MCP 授权，令牌绑定 OO Server 身份、设备身份、连接 UUID 和 OAuth 目标。OAuth Token 不上传 OO Server。

私有管道和设备协议增加有界、有类型、带 attempt/revision/generation 的授权动作与结果。私有管道允许传递给 GUI 的授权 URL，事件日志及设备状态回报不复制完整 URL 或令牌；GUI 不导入 MCP 执行实现。

### MCP 服务自己发起的登录

部分 stdio MCP 自己持有 OAuth 会话，OO 不能统一接管其内部 token/cache。对 SDK 实际支持的 URL elicitation，提供受控的“服务请求打开登录页面”交互，并传回完成、拒绝或取消结果；登录链接不进入模型上下文。

授权等待采用独立期限，不能套用普通握手超时或把数据库事务悬挂数分钟。等待交互期间仍存活的 transport/stdio 进程计入现有资源上限，清理完成后才释放。此路径先用受控 MCP 测试服务验证，并核对目标 SDK/协商协议的能力；不向不支持此机制的服务宣告支持。任意表单 elicitation 留作后续独立功能。

## 7. 失效与清理规则

- OAuth 流程仅由显式用户操作启动；后台任务遇到无效授权时报告需要登录，不自动连续打开浏览器。
- 同一主体和连接最多一个有效授权尝试，默认 10 分钟到期；取消、配置替换、连接删除、账号删除和设备归属变化使旧尝试失效。迟到回调不得重新写入凭据。
- 改变地址、issuer、应用身份或认证主体时，旧授权不能流向新目标；名称不是凭据存储键。
- access token 更新不重建全部连接或重新登记所有工具；scope/主体改变则刷新目录，旧授权 revision 的路由失效。
- 刷新结果和授权回调提交时再次校验连接与授权 revision；旧操作不能覆盖重新登录或删除之后的状态。
- 断开授权立即阻止 OO 后续调用并删除本地凭据；提供方支持撤销端点时尝试远端撤销，界面区分本地清除与远端撤销结果。
- 设备离线时的清除操作显示待设备处理；重连先应用清除/配置变更，再启动 MCP，不能声称离线凭据已经删除。
- 保留取消、结果不明、stdio 进程树回收、迟到结果丢弃等既有合同。停用保留配置与授权；删除移除连接和其授权。

## 8. API、数据与前端落点

以稳定连接 ID 提供逐连接 CRUD、检查、发起/取消授权、断开授权等操作；不用整份 JSON 编辑来表达登录。并发编辑继续使用 revision 校验。Server 配置管理操作要求管理员权限；用户授权操作只影响调用者自己的授权。

数据库持久化连接定义、加密的 Server 凭据/静态配置凭据及 Server 授权尝试。Device OAuth 生成的 Token 和 refresh token 留在系统凭据库，Server 只记录其非秘密状态；已有静态配置按授权下发给设备。管理员的能力选择是允许范围，用户实际可用范围还须与个人授权发现的目录取交集。

前端增加“连接”入口，按 Server / Device 筛选，展示归属、认证、可用状态和操作。复用当前 API、权限与设备列表，不复制一套新身份系统。原管理员/设备 MCP 入口导向对应连接视图，旧整表编辑流程直接替换。

主要修改位置：Server MCP 模型/服务/API/supervisor、设备配置/注册/路由协议、Client MCP runtime、凭据模块、GUI/Core 管道、前端 MCP 表单/列表、OpenAPI 与相关文档。

## 9. 阶段 B 验收

| 场景 | 可验证结果 |
| --- | --- |
| 保存未授权配置 | 连接保留为需要登录，不要求先成功发现工具 |
| Server / Device 首次 OAuth | 各自在正确浏览器和回调位置完成，发现并实际调用只读工具 |
| 不支持动态注册的提供方 | 使用预注册应用完成流程，错误清楚且没有静默换用另一身份 |
| 两用户、同一 Server 安装 | 各用各的授权与目录；未登录用户得不到另一人的工具或结果 |
| A/B 共用 Slack 类 endpoint | 并发调用、刷新和重启后仍只返回各自消息；B 伪造 A 的 ID、会话、state 或旧路由均在上游调用前被拒绝 |
| 管理员与个人授权 | 管理员的安装权限不能读取或使用 A 的个人授权；个人授权不能自动变为共享授权 |
| 共享身份 | 明确显示共享范围；普通用户不能替换凭据 |
| 同一授权、多个会话 | 分别拥有运行实例；并发过期只完成一次刷新，轮换后的 refresh token 正确持久化 |
| 取消、重复/迟到回调、删除期间回调 | 尝试失效后无法写入或重新启用授权 |
| 重启与断线 | 已保存授权可复用；未完成设备授权回到需要登录；不重放结果不明的写操作 |
| 一个连接不可用 | 普通聊天及其余连接可用；原因可见且没有错误路由 |
| 设备离线删除授权 | 状态显示待处理；重连清除后才能继续设备 MCP 初始化 |
| URL elicitation | 链接只到用户交互入口，响应有归属与期限，取消后不执行相关后续操作 |
| 日志、聊天历史、API、IPC 状态 | 无 Token、refresh token、client secret 或认证完整请求泄露 |
| 工具、资源、模板、prompts | 保留已有四类能力、选择策略、名称规则和逐会话隔离 |

用本地 OAuth 授权服务器和真实 HTTP/stdio 进程覆盖整个流程，不能只 mock 最终 token。Notion、GitHub 作为外部验收样本；外部账号与应用配置到位后再做实际只读调用。缺少账号时明确记为未实测，不让 mock 结果替代服务兼容性结论。

Linux 验证真实托盘、凭据库、浏览器回调、重启和清理；Windows/macOS 继续原生 CI，新增授权的桌面行为列入待设备验收项。

## 10. 实施顺序

1. 范围和授权归属已确认，多用户隔离作为必须通过的验收项。
2. 阶段 A：依赖升级、锁定和现有能力回归，形成独立基线。
3. 阶段 B1：连接记录、权限、状态与 CRUD；保留静态认证的完整使用路径。
4. 阶段 B2：Server 个人/共享 OAuth、令牌刷新和 WebUI 授权交互。
5. 阶段 B3：Device OAuth、系统凭据、托盘授权与 URL elicitation。
6. 全链路验收并记录实测边界；整体 WebUI 重设计另行立项。

## 参考

- [Pydantic AI 2.55.0 release notes](https://github.com/pydantic/pydantic-ai/releases/tag/v2.55.0)
- [Harness 0.55.0](https://pypi.org/project/pydantic-ai-harness/0.55.0/)、[FastMCP 4.1.0](https://pypi.org/project/fastmcp-slim/4.1.0/)、[MCP SDK 2.3.0](https://pypi.org/project/mcp/2.3.0/)
- [FastMCP 3 → 4 升级](https://gofastmcp.com/getting-started/upgrading/from-fastmcp-3)
- [FastMCP OAuth](https://gofastmcp.com/clients/auth/oauth)
- [MCP 授权规范](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
- [GitHub 远程 MCP 主机集成](https://github.com/github/github-mcp-server/blob/main/docs/host-integration.md)
- [GitHub stdio OAuth](https://github.com/github/github-mcp-server/blob/main/docs/oauth-login.md)
- [Notion MCP](https://developers.notion.com/guides/mcp/overview)
- [uv 锁文件](https://docs.astral.sh/uv/concepts/projects/layout/)、[导出锁定依赖](https://docs.astral.sh/uv/concepts/projects/export/)
- [现有会话隔离设计](2026-10-02-conversation-server-mcp-lifecycle.md)
- [现有 Tray Client 设计](2026-10-04-tray-client-design.zh.md)
