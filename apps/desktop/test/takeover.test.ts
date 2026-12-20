/** Takeover lock state machine: cooperative ↔ human_takeover + guard. */

import { describe, expect, it } from "vitest";

import { TakeoverLock } from "../src/main/cobrowser/takeover";

describe("TakeoverLock", () => {
  it("starts cooperative and guards allow agent commands", () => {
    const lock = new TakeoverLock();
    expect(lock.state).toBe("cooperative");
    expect(lock.humanActive).toBe(false);
    const guard = lock.guard();
    expect(guard.allowed).toBe(true);
    expect(guard.reason).toBeUndefined();
  });

  it("takeover pauses agent commands with the explicit human_takeover_active state", () => {
    const lock = new TakeoverLock();
    lock.takeover();
    expect(lock.state).toBe("human_takeover");
    expect(lock.humanActive).toBe(true);

    const guard = lock.guard();
    expect(guard.allowed).toBe(false);
    expect(guard.state).toBe("human_takeover");
    expect(guard.reason?.code).toBe("human_takeover_active");
    expect(guard.reason?.message).toContain("hand back");
  });

  it("hand-back resumes agent control instantly (latest login state persists)", () => {
    const lock = new TakeoverLock();
    lock.takeover();
    lock.handBack();
    expect(lock.state).toBe("cooperative");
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