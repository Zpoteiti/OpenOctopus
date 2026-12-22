export * from "./types";
export {
  ScreenCache,
  computeGrayscaleDiff,
  toGrayscaleThumbnail,
  DEFAULT_DIFF_THRESHOLD,
  DEFAULT_MAX_CACHE_ENTRIES,
  THUMB_WIDTH,
  THUMB_HEIGHT,
  CACHE_KEY_PREFIX,
  type CachedFrame,
  type ProcessFrameOptions,
  type ProcessFrameResult,
  type ScreenCacheOptions,
} from "./screen-cache";
export {
  GameGuard,
  DEFAULT_GAME_GUARD_TTL_MS,
  type GameGuardOptions,
} from "./game-guard";
export {
  FastPath,
  FastPathDispatcher,
  FastPathExecutor,
  createFastPath,
  executeFastAction,
  fastActionRequiresConfirm,
  getFastActionSpec,
  isFastActionName,
  validateFastActionTarget,
  type FastActionSpec,
  type TargetValidation,
} from "./fast-path";
export {
  DesktopController,
  createDesktopController,
  normalizeToPixels,
  type ClickToolArgs,
  type ScreenCaptureToolArgs,
  type ScrollToolArgs,
} from "./desktop-controller";
export {
  createDesktopAdapter,
  UnavailableDesktopAdapter,
  LinuxDesktopAdapter,
  LinuxDesktopAdapter as LinuxAdapter,
  WindowsDesktopAdapter,
  WindowsDesktopAdapter as WindowsAdapter,
  MacOSDesktopAdapter,
  MacOSDesktopAdapter as MacOSAdapter,
  LINUX_ATSPI_SCRIPT,
  type LinuxAdapterOptions,
  type LinuxBackend,
} from "./adapters";
