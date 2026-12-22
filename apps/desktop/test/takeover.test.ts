/** Takeover lock state machine: cooperative ↔ human_takeover + guard. */

import { describe, expect, it } from "vitest";

import { TakeoverLock } from "../src/main/cobrowser/takeover";

describe("TakeoverLock", () => {
  it("starts cooperative and guards allow agent commands", () => {
    const lock = new TakeoverLock();
    expect(lock.state).toBe("cooperative");
    expect(lock.humanActive).toBe(false);
    expect(lock.reason).toBeNull();
    expect(lock.detail).toBeNull();
    expect(lock.getSnapshot()).toEqual({ state: "cooperative", reason: null, detail: null });
    const guard = lock.guard();
    expect(guard.allowed).toBe(true);
    expect(guard.reason).toBeUndefined();
  });

  it("takeover pauses agent commands with the explicit human_takeover_active state", () => {
    const lock = new TakeoverLock();
    lock.takeover();
    expect(lock.state).toBe("human_takeover");
    expect(lock.humanActive).toBe(true);
    expect(lock.reason).toBe("manual");
    expect(lock.detail).toBeNull();

    const guard = lock.guard();
    expect(guard.allowed).toBe(false);
    expect(guard.state).toBe("human_takeover");
    expect(guard.reason?.code).toBe("human_takeover_active");
    expect(guard.reason?.message).toContain("hand back");
  });

  it("stores reason + detail and surfaces them in guard messages", () => {
    const lock = new TakeoverLock();
    lock.takeover("captcha", "complete the slide puzzle");
    expect(lock.getSnapshot()).toEqual({
      state: "human_takeover",
      reason: "captcha",
      detail: "complete the slide puzzle",
    });
    const guard = lock.guard();
    expect(guard.allowed).toBe(false);
    expect(guard.reason?.message).toContain("captcha");
    expect(guard.reason?.message).toContain("complete the slide puzzle");
  });

  it("hand-back resumes agent control instantly and resets reason/detail", () => {
    const lock = new TakeoverLock();
    lock.takeover("login", "sign in with SSO");
    lock.handBack();
    expect(lock.state).toBe("cooperative");
    expect(lock.reason).toBeNull();
    expect(lock.detail).toBeNull();
    expect(lock.getSnapshot()).toEqual({ state: "cooperative", reason: null, detail: null });
    expect(lock.guard().allowed).toBe(true);
  });

  it("transitions are idempotent and notify listeners", () => {
    const lock = new TakeoverLock();
    const seen: string[] = [];
    const unsubscribe = lock.onChange((state) => seen.push(state));

    lock.takeover();
    lock.takeover(); // idempotent: no second notification
    lock.handBack();
    lock.handBack(); // idempotent

    expect(seen).toEqual(["human_takeover", "cooperative"]);

    unsubscribe();
    lock.takeover();
    expect(seen).toEqual(["human_takeover", "cooperative"]); // listener detached
  });
});
