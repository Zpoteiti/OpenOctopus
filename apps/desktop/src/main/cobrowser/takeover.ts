/**
 * Takeover lock state machine (PURE — unit-testable without Electron).
 *
 * One-click "接管操作 (登录 / 过验证码) ↔ 交回 OvO":
 *
 *   cooperative ──takeover()──▶ human_takeover
 *   human_takeover ──handBack()──▶ cooperative
 *
 * While a human holds the lock, Agent browser commands are PAUSED and every
 * attempt returns the explicit `human_takeover_active` state (the model sees
 * it and can retry after hand-back); the user completes login/CAPTCHA in the
 * SAME window, then hands back — the Agent immediately resumes with the
 * latest login state (cookies persist in the partition).
 */

export type TakeoverState = "cooperative" | "human_takeover";

export type TakeoverReason = "manual" | "human_input" | "captcha" | "2fa" | "payment" | "login";

export interface TakeoverGuardResult {
  allowed: boolean;
  state: TakeoverState;
  /** Present when paused: the explicit human-takeover signal. */
  reason?: { code: "human_takeover_active"; message: string };
}

export interface TakeoverSnapshot {
  state: TakeoverState;
  reason: TakeoverReason | null;
  detail: string | null;
}

export class TakeoverLock {
  private _state: TakeoverState = "cooperative";
  private _reason: TakeoverReason | null = null;
  private _detail: string | null = null;
  private readonly listeners: Array<(state: TakeoverState) => void> = [];

  get state(): TakeoverState {
    return this._state;
  }

  get humanActive(): boolean {
    return this._state === "human_takeover";
  }

  get reason(): TakeoverReason | null {
    return this._reason;
  }

  get detail(): string | null {
    return this._detail;
  }

  getSnapshot(): TakeoverSnapshot {
    return { state: this._state, reason: this._reason, detail: this._detail };
  }

  /** The human grabs the wheel (login / CAPTCHA). Idempotent. */
  takeover(reason: TakeoverReason = "manual", detail?: string): TakeoverState {
    const nextDetail = detail ?? null;
    const changed =
      this._state !== "human_takeover" ||
      this._reason !== reason ||
      this._detail !== nextDetail;
    this._state = "human_takeover";
    this._reason = reason;
    this._detail = nextDetail;
    if (changed) this._emit();
    return this._state;
  }

  /** The human hands control back to OvO. Idempotent. */
  handBack(): TakeoverState {
    const changed =
      this._state !== "cooperative" || this._reason !== null || this._detail !== null;
    this._state = "cooperative";
    this._reason = null;
    this._detail = null;
    if (changed) this._emit();
    return this._state;
  }

  /** Guard one Agent browser command against the lock. */
  guard(): TakeoverGuardResult {
    if (this._state === "cooperative") {
      return { allowed: true, state: this._state };
    }
    const context = this._reason
      ? ` (reason: ${this._reason}${this._detail ? ` — ${this._detail}` : ""})`
      : "";
    return {
      allowed: false,
      state: this._state,
      reason: {
        code: "human_takeover_active",
        message:
          `a human is operating the co-browser (login / CAPTCHA); hand back to OvO to resume agent control${context}`,
      },
    };
  }

  onChange(listener: (state: TakeoverState) => void): () => void {
    this.listeners.push(listener);
    return () => {
      const index = this.listeners.indexOf(listener);
      if (index !== -1) this.listeners.splice(index, 1);
    };
  }

  private _emit(): void {
    for (const listener of [...this.listeners]) listener(this._state);
  }
}
