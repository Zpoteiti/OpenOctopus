/**
 * Reusable Cloudflare Turnstile widget (explicit rendering).
 *
 * Returns `null` when `siteKey` is empty so local dev, CI and the dev
 * deployment are completely unchanged. The Turnstile script is loaded once
 * via a singleton promise. Tokens are single-use: bump `resetSignal` after
 * every submit attempt to reset the widget.
 */

import { useEffect, useRef, useState } from "react";

import { useI18n } from "../lib/i18n";

interface TurnstileRenderOptions {
  sitekey: string;
  action?: string;
  theme?: "auto" | "light" | "dark";
  callback?: (token: string) => void;
  "expired-callback"?: () => void;
  "error-callback"?: () => void;
}

interface TurnstileApi {
  render: (container: HTMLElement, options: TurnstileRenderOptions) => string;
  reset: (widgetId?: string) => void;
  remove: (widgetId?: string) => void;
}

declare global {
  interface Window {
    turnstile?: TurnstileApi;
  }
}

const TURNSTILE_SCRIPT_URL =
  "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
const TURNSTILE_SCRIPT_ATTR = "data-ovo-turnstile";

let loaderPromise: Promise<void> | null = null;

function loadTurnstile(): Promise<void> {
  if (typeof window === "undefined") return Promise.resolve();
  if (window.turnstile) return Promise.resolve();
  if (loaderPromise) return loaderPromise;

  loaderPromise = new Promise<void>((resolve, reject) => {
    const existing = document.querySelector<HTMLScriptElement>(
      `script[${TURNSTILE_SCRIPT_ATTR}="1"]`,
    );
    if (existing && !window.turnstile) {
      existing.addEventListener("load", () => resolve(), { once: true });
      existing.addEventListener(
        "error",
        () => {
          loaderPromise = null;
          reject(new Error("turnstile script failed to load"));
        },
        { once: true },
      );
      return;
    }

    const script = document.createElement("script");
    script.src = TURNSTILE_SCRIPT_URL;
    script.async = true;
    script.defer = true;
    script.setAttribute(TURNSTILE_SCRIPT_ATTR, "1");
    script.onload = () => resolve();
    script.onerror = () => {
      loaderPromise = null;
      script.remove();
      reject(new Error("turnstile script failed to load"));
    };
    document.head.appendChild(script);
  });

  return loaderPromise;
}

export interface TurnstileWidgetProps {
  siteKey: string;
  action: string;
  /** Increment after every submit attempt to reset the single-use token. */
  resetSignal?: number;
  onToken?: (token: string | null) => void;
  testId?: string;
}

export function TurnstileWidget(props: TurnstileWidgetProps) {
  if (!props.siteKey) return null;
  return <TurnstileWidgetInner {...props} />;
}

function TurnstileWidgetInner({
  siteKey,
  action,
  resetSignal = 0,
  onToken,
  testId = "turnstile-widget",
}: TurnstileWidgetProps) {
  const { t } = useI18n();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const widgetIdRef = useRef<string | null>(null);
  const onTokenRef = useRef<((token: string | null) => void) | undefined>(onToken);
  onTokenRef.current = onToken;
  const lastResetRef = useRef(resetSignal);
  const [error, setError] = useState(false);
  const [renderNonce, setRenderNonce] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setError(false);
    onTokenRef.current?.(null);

    const container = containerRef.current;
    if (!container) return undefined;

    void loadTurnstile()
      .then(() => {
        if (cancelled) return;
        const api = window.turnstile;
        if (!api) {
          setError(true);
          return;
        }
        widgetIdRef.current = api.render(container, {
          sitekey: siteKey,
          action,
          theme: "auto",
          callback: (token) => {
            if (cancelled) return;
            setError(false);
            onTokenRef.current?.(token);
          },
          "expired-callback": () => {
            if (!cancelled) onTokenRef.current?.(null);
          },
          "error-callback": () => {
            if (!cancelled) {
              setError(true);
              onTokenRef.current?.(null);
            }
          },
        });
      })
      .catch(() => {
        if (!cancelled) {
          setError(true);
          onTokenRef.current?.(null);
        }
      });

    return () => {
      cancelled = true;
      const widgetId = widgetIdRef.current;
      widgetIdRef.current = null;
      if (widgetId && window.turnstile?.remove) {
        try {
          window.turnstile.remove(widgetId);
        } catch {
          // Widget may already be gone after a script reload.
        }
      }
    };
  }, [siteKey, action, renderNonce]);

  useEffect(() => {
    if (resetSignal === lastResetRef.current) return;
    lastResetRef.current = resetSignal;
    onTokenRef.current?.(null);
    const widgetId = widgetIdRef.current;
    if (widgetId && window.turnstile?.reset) {
      try {
        window.turnstile.reset(widgetId);
      } catch {
        // Reset failures surface via error-callback/retry.
      }
    }
  }, [resetSignal]);

  const retry = () => {
    setError(false);
    onTokenRef.current?.(null);
    setRenderNonce((current) => current + 1);
  };

  return (
    <div data-testid={testId} className="space-y-1">
      <div ref={containerRef} />
      {error && (
        <div
          role="alert"
          data-testid={`${testId}-error`}
          className="flex items-center justify-between gap-2 text-xs"
          style={{ color: "var(--danger)" }}
        >
          <span>{t("auth.turnstileError")}</span>
          <button
            type="button"
            data-testid={`${testId}-retry`}
            onClick={retry}
            className="ovo-btn shrink-0 text-xs"
          >
            {t("auth.turnstileRetry")}
          </button>
        </div>
      )}
    </div>
  );
}
