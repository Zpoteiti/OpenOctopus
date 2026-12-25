/**
 * @ovo/device-agent — the shared Device tentacle engine (Phase 3 P3-PR2).
 *
 * PURE Node/TS: zero Electron/X11 dependencies. The Electron desktop
 * (apps/desktop) and the headless Linux CLI (apps/agent-cli) consume 100% of
 * this engine; the wire contract comes from the frozen `@ovo/protocol`
 * package (Device RPC v4).
 */

export {
  DeviceAgent,
  restFetchFreshPairingCode,
  type DeviceAgentOptions,
  type DeviceAgentStatus,
  type WebSocketLike,
} from "./agent";
export { DEVICE_RPC_PROTOCOL_V4, DEVICE_RPC_OPS, type DeviceRpcOp } from "./contract";
export * from "./desktop";
export {
  CommandExecutor,
  type ExecResult,
} from "./command-executor";
export {
  STREAMING_EXCEL_THRESHOLD_BYTES,
  formatExcelSummaryMarkdown,
  summarizeExcelFile,
  summarizeExcelFileStreaming,
  type ExcelSummary,
  type SheetSummary,
  type SummarizeExcelOptions,
} from "./excel-summary";
export {
  FileExecutor,
  type FileEntry,
  type FileReadResult,
  type FileWriteResult,
  type GlobMatch,
  type GrepMatch,
} from "./file-executor";
export { normalizeRelativePath, PathEscapeError } from "./paths";
export {
  DeviceMcpManager,
  type AuthorizeServerResult,
  type CachedToolInfo,
  type DeviceMcpManagerOptions,
  type ListLocalServersResult,
  type LocalServerInfo,
  type LocalServerStatus,
  type LocalServerTransport,
  type MountedChild,
} from "./mcp-manager";
export {
  defaultMcpConfigPath,
  defaultOAuthTokensPath,
  isRemoteEntry,
  isStdioEntry,
  loadMcpConfig,
  saveMcpConfig,
  validateMcpConfig,
  type LoadedMcpConfig,
  type LocalMcpConfigFile,
  type LocalMcpServerEntry,
  type LocalRemoteMcpConfig,
  type LocalStdioMcpConfig,
} from "./mcp-config";
export {
  AuthRequiredError,
  DeviceOAuthClientProvider,
  EncryptedOAuthSecretStore,
  FileOAuthSecretStore,
  LoopbackCallbackServer,
  type DeviceOAuthClientProviderOptions,
  type OAuthEncryptionCodec,
  type OAuthSecretStore,
  type PersistedOAuthEntry,
} from "./mcp-oauth";
export {
  NullBrowserHandler,
  type BrowserActionResult,
  type BrowserHandler,
} from "./browser-handler";export {
  ED25519_PUBLIC_KEY_BYTES,
  ED25519_SIGNATURE_BYTES,
  InsecureServerUrlError,
  SERVER_IDENTITY_CHALLENGE_PATH,
  SERVER_IDENTITY_CONTEXT,
  SERVER_IDENTITY_MAX_CLOCK_SKEW_SECONDS,
  ServerIdentityMismatchError,
  computeServerFingerprint,
  isLocalLoopbackHost,
  serverChallengeMessage,
  validateServerUrl,
  verifyServerIdentity,
  type ServerIdentityResult,
  type VerifyServerIdentityOptions,
} from "./server-trust";
