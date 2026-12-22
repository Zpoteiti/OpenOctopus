/**
 * Sensitive-page heuristics (PURE — unit-testable without Electron).
 *
 * Detects CAPTCHA / 2FA / payment / login gates so the co-browser can pause
 * and hand control to the human before the Agent types into the wrong place.
 * Patterns are deliberately narrow to avoid false triggers on blog articles,
 * docs, or pages that merely have a navbar "Sign in" link.
 */

export interface SensitivePageInput {
  url: string;
  title?: string;
  textSnippet?: string;
  hasPasswordField?: boolean;
}

export interface SensitivePageResult {
  triggered: boolean;
  kind?: "captcha" | "2fa" | "payment" | "login";
  reason?: string;
}

const CAPTCHA_PATTERNS: RegExp[] = [
  /recaptcha/i,
  /hcaptcha/i,
  /challenges\.cloudflare\.com/i,
  /turnstile/i,
  /verify you are human/i,
  /人机验证/,
  /安全验证/,
];

const OTP_STRONG =
  /\b(2fa|mfa|totp|two-factor|one-time[- ]?(?:code|passcode)|authenticator)\b/i;
const OTP_ZH = /两步验证|双重验证|动态口令|验证码/;

const OTP_INPUT_CUES: RegExp[] = [
  /\b(enter|type|input|provide|submit)\b[^.\n]{0,40}\b(code|passcode|otp|pin|token)\b/i,
  /\b(verification|security|authentication)\s+code\b/i,
  /\b6[- ]?digit\b/i,
  /\bauthenticator\s+app\b/i,
  /\bone[- ]?time\s+(?:code|passcode)\b/i,
  /(输入|请输入|填入|填写)[^。\n]{0,12}(验证码|动态口令|口令|校验码)/,
  /验证码已发送/,
  /6\s*位(数字)?验证码/,
];

const PAYMENT_URL_PATTERNS: RegExp[] = [
  /checkout\.stripe\.com/i,
  /\/checkout(?:[\/?#]|$)/i,
  /3d-secure/i,
  /(?:^|[\/._-])3ds(?:[\/._-]|$)/i,
];

const PAYMENT_TEXT_PATTERNS: RegExp[] = [
  /\bcard\s+number\b/i,
  /\bcvv\b/i,
  /收银台/,
  /确认支付/,
];

const AUTH_ROUTE_PATTERN =
  /(?:^|\/)(login|signin|sign-in|sign_in|auth|sso|oauth|signon|session|2fa|mfa|verify|verification|challenge)(?:\/|$)/i;

const AUTH_HOSTS = ["accounts.google.com", "login.microsoftonline.com", "login.live.com"];

function normalizeUrl(url: string): { raw: string; host: string; path: string } {
  const raw = url.trim();
  try {
    const parsed = new URL(raw);
    return { raw, host: parsed.hostname.toLowerCase(), path: parsed.pathname.toLowerCase() };
  } catch {
    return { raw, host: "", path: raw.toLowerCase() };
  }
}

function hasAuthRoute(url: string): boolean {
  const { raw, host, path } = normalizeUrl(url);
  if (AUTH_HOSTS.some((item) => host === item || host.endsWith(`.${item}`))) return true;
  if (AUTH_ROUTE_PATTERN.test(path)) return true;
  // Hosts like login.example.com / auth.example.com / sso.example.com.
  if (/^(login|signin|auth|sso|accounts)\./i.test(host)) return true;
  return /(?:^|[\/])(login|signin|sign-in|auth|sso|oauth)(?:[\/?#]|$)/i.test(raw);
}

export function detectSensitivePage(input: SensitivePageInput): SensitivePageResult {
  const url = typeof input.url === "string" ? input.url : "";
  const title = typeof input.title === "string" ? input.title : "";
  const text = typeof input.textSnippet === "string" ? input.textSnippet : "";
  const combined = `${url}\n${title}\n${text}`;

  // 1. CAPTCHA / bot challenges.
  if (CAPTCHA_PATTERNS.some((pattern) => pattern.test(combined))) {
    return {
      triggered: true,
      kind: "captcha",
      reason: "CAPTCHA / human verification challenge detected",
    };
  }

  // 2. 2FA / OTP gates — require an auth route or clear input cues so blog
  //    articles that merely mention 2FA / 验证码 never trigger.
  const authRoute = hasAuthRoute(url);
  const otpInputCue = OTP_INPUT_CUES.some((pattern) => pattern.test(text));
  if ((OTP_STRONG.test(combined) || OTP_ZH.test(combined)) && (authRoute || otpInputCue)) {
    return {
      triggered: true,
      kind: "2fa",
      reason: "Two-factor / one-time-code verification detected",
    };
  }

  // 3. Payment / checkout — URL payment host/path or a strong payment phrase
  //    (plain mentions of the word "payment" do not trigger).
  if (
    PAYMENT_URL_PATTERNS.some((pattern) => pattern.test(url)) ||
    PAYMENT_TEXT_PATTERNS.some((pattern) => pattern.test(text))
  ) {
    return {
      triggered: true,
      kind: "payment",
      reason: "Payment / checkout form detected",
    };
  }

  // 4. Login — ONLY with a real password field on an auth-like route.
  if (input.hasPasswordField === true && authRoute) {
    return {
      triggered: true,
      kind: "login",
      reason: "Login form with password field detected",
    };
  }

  return { triggered: false };
}
