/** security-policy: managed policy file — path resolution, tolerant parsing, URL validation. */

import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  defaultPolicyPath,
  isServerUrlAllowed,
  loadSecurityPolicy,
  parseSecurityPolicy,
  resolveConfirmExecLocally,
  type PolicyReader,
} from "../src/main/security-policy";

function readerFor(content: string | Error): PolicyReader {
  return () => {
    if (content instanceof Error) throw content;
    return content;
  };
}

describe("security-policy", () => {
  let dir: string | null = null;

  afterEach(async () => {
    vi.restoreAllMocks();
    if (dir) await rm(dir, { recursive: true, force: true });
    dir = null;
  });

  it("resolves the managed policy path per platform", () => {
    expect(defaultPolicyPath("linux", {})).toBe("/etc/openoctopus/policy.json");
    expect(defaultPolicyPath("darwin", {})).toBe(
      "/Library/Application Support/OpenOctopus/policy.json",
    );
    expect(defaultPolicyPath("win32", {})).toBe("C:\\ProgramData\\OpenOctopus\\policy.json");
    expect(defaultPolicyPath("win32", { ProgramData: "D:\\Data" })).toBe(
      "D:\\Data\\OpenOctopus\\policy.json",
    );
  });

  it("lets OVO_POLICY_FILE override the platform default", () => {
    expect(defaultPolicyPath("linux", { OVO_POLICY_FILE: "/tmp/custom-policy.json" })).toBe(
      "/tmp/custom-policy.json",
    );
    expect(defaultPolicyPath("linux", { OVO_POLICY_FILE: "  " })).toBe(
      "/etc/openoctopus/policy.json",
    );
  });

  it("reads a real policy file through the default reader", async () => {
    dir = await mkdtemp(path.join(tmpdir(), "ovo-policy-"));
    const file = path.join(dir, "policy.json");
    await writeFile(
      file,
      JSON.stringify({
        lockedServerUrl: "https://cloud.example.com",
        requireServerIdentity: true,
        confirmExecLocally: true,
      }),
      "utf-8",
    );
    expect(loadSecurityPolicy(file)).toEqual({
      lockedServerUrl: "https://cloud.example.com",
      requireServerIdentity: true,
      confirmExecLocally: true,
    });
  });

  it("returns an empty policy for missing or unreadable files", () => {
    expect(loadSecurityPolicy("/nonexistent/policy.json", readerFor(new Error("ENOENT")))).toEqual(
      {},
    );
    expect(loadSecurityPolicy("/nonexistent/policy.json", readerFor(new Error("EACCES")))).toEqual(
      {},
    );
    expect(loadSecurityPolicy("/etc/openoctopus/policy.json")).toEqual({}); // not present here
  });

  it("ignores invalid JSON and non-object files (never throws)", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(loadSecurityPolicy("p", readerFor("{not json"))).toEqual({});
    expect(loadSecurityPolicy("p", readerFor("[1, 2]"))).toEqual({});
    expect(loadSecurityPolicy("p", readerFor("null"))).toEqual({});
    expect(loadSecurityPolicy("p", readerFor('"str"'))).toEqual({});
    expect(loadSecurityPolicy("p", readerFor(""))).toEqual({});
    expect(warn).toHaveBeenCalled();
  });

  it("validates lockedServerUrl: https anywhere, http only on loopback", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);

    // Accepted and normalized to an origin.
    expect(parseSecurityPolicy('{"lockedServerUrl":"https://Example.COM:443/"}')).toEqual({
      lockedServerUrl: "https://example.com",
    });
    expect(parseSecurityPolicy('{"lockedServerUrl":"http://127.0.0.1:8090/"}')).toEqual({
      lockedServerUrl: "http://127.0.0.1:8090",
    });
    expect(parseSecurityPolicy('{"lockedServerUrl":"https://cloud.example.com:8443"}')).toEqual({
      lockedServerUrl: "https://cloud.example.com:8443",
    });
    expect(warn).not.toHaveBeenCalled();

    // Rejected (ignored, with a warning that never echoes credentials).
    for (const bad of [
      "http://cloud.example.com",
      "ws://127.0.0.1:8090",
      "ftp://cloud.example.com",
      "not a url",
      "",
      "   ",
      "https://admin:secret@cloud.example.com",
      42,
      null,
      true,
    ]) {
      const policy = parseSecurityPolicy(JSON.stringify({ lockedServerUrl: bad, confirmExecLocally: true }));
      expect(policy, String(bad)).toEqual({ confirmExecLocally: true });
    }
    expect(warn).toHaveBeenCalled();
    for (const call of warn.mock.calls) expect(String(call[0])).not.toContain("secret");
  });

  it("accepts only literal true for the boolean switches", () => {
    expect(
      parseSecurityPolicy(
        '{"requireServerIdentity":"yes","confirmExecLocally":1,"extra":"ignored"}',
      ),
    ).toEqual({});
    expect(parseSecurityPolicy('{"requireServerIdentity":false}')).toEqual({});
  });

  it("isServerUrlAllowed enforces the lock by origin", () => {
    const policy = parseSecurityPolicy('{"lockedServerUrl":"https://cloud.example.com"}');
    expect(isServerUrlAllowed(policy, "https://cloud.example.com")).toBe(true);
    expect(isServerUrlAllowed(policy, "https://cloud.example.com/")).toBe(true);
    expect(isServerUrlAllowed(policy, "https://cloud.example.com:443/api")).toBe(true);
    expect(isServerUrlAllowed(policy, "https://evil.example.com")).toBe(false);
    expect(isServerUrlAllowed(policy, "http://cloud.example.com")).toBe(false);
    expect(isServerUrlAllowed(policy, "not a url")).toBe(false);

    // No lock configured -> any server is allowed.
    expect(isServerUrlAllowed({}, "http://anything.example")).toBe(true);
  });

  it("resolveConfirmExecLocally enforces the managed policy floor", () => {
    expect(resolveConfirmExecLocally({}, true)).toEqual({
      confirmExecLocally: true,
      locked: false,
    });
    expect(resolveConfirmExecLocally({}, false)).toEqual({
      confirmExecLocally: false,
      locked: false,
    });
    expect(resolveConfirmExecLocally({ confirmExecLocally: true }, false)).toEqual({
      confirmExecLocally: true,
      locked: true,
    });
    expect(resolveConfirmExecLocally({ confirmExecLocally: true }, true)).toEqual({
      confirmExecLocally: true,
      locked: true,
    });
  });
});
