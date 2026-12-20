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

export interface TakeoverGuardResult {
  allowed: boolean;
  state: TakeoverState;
  /** Present when paused: the explicit human-takeover signal. */
  reason?: { code: "human_takeover_active"; message: string };
}

export class TakeoverLock {
  private _state: TakeoverState = "cooperative";
  private readonly listeners: Array<(state: TakeoverState) => void> = [];

  get state(): TakeoverState {
    return this._state;
  }

  get humanActive(): boolean {
    return this._state === "human_takeover";
  }

  /** The human grabs the wheel (login / CAPTCHA). Idempotent. */
  takeover(): TakeoverState {
    if (this._state !== "human_takeover") {
      this._state = "human_takeover";
      this._emit();
    }
    return this._state;
  }

  /** The human hands control back to OvO. Idempotent. */
  handBack(): TakeoverState {
    if (this._state !== "cooperative") {
      this._state = "cooperative";
      this._emit();
    }
    return this._state;
  }

  /** Guard one Agent browser command against the lock. */
  guard(): TakeoverGuardResult {
    if (this._state === "cooperative") {
      return { allowed: true, state: this._state };
    }
    return {
      allowed: false,
      state: this._state,
      reason: {
        code: "human_takeover_active",
        message:
          "a human is operating the co-browser (login / CAPTCHA); hand back to OvO to resume agent control",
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