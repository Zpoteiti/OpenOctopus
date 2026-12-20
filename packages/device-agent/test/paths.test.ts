/** Path normalization parity with the server's `normalize_relative_path`. */

import { describe, expect, it } from "vitest";

import { normalizeRelativePath, PathEscapeError } from "../src/paths";

describe("normalizeRelativePath (v1 empty-path iron law)", () => {
  it("normalizes empty-ish paths to the root", () => {
    expect(normalizeRelativePath("")).toBe(".");
    expect(normalizeRelativePath(null)).toBe(".");
    expect(normalizeRelativePath(undefined)).toBe(".");
    expect(normalizeRelativePath("   ")).toBe(".");
    expect(normalizeRelativePath("/")).toBe(".");
    expect(normalizeRelativePath(".")).toBe(".");
  });

  it("collapses redundant segments", () => {
    expect(normalizeRelativePath("./a/./b")).toBe("a/b");
    expect(normalizeRelativePath("a//b")).toBe("a/b");
    expect(normalizeRelativePath("/a/b/")).toBe("a/b");
  });

  it("supports .. segment popping", () => {
    expect(normalizeRelativePath("a/b/../c")).toBe("a/c");
  });

  it("rejects escapes beyond the root", () => {
    expect(() => normalizeRelativePath("../x")).toThrow(PathEscapeError);
    expect(() => normalizeRelativePath("a/../../x")).toThrow(PathEscapeError);
  });
});