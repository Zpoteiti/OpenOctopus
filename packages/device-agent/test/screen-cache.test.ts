import { describe, expect, it } from "vitest";

import {
  CACHE_KEY_PREFIX,
  DEFAULT_MAX_CACHE_ENTRIES,
  ScreenCache,
  computeGrayscaleDiff,
  toGrayscaleThumbnail,
} from "../src/desktop/screen-cache";

function grayFrame(value: number, width = 64, height = 36): Buffer {
  return Buffer.alloc(width * height, value);
}

function patternFrame(seed: number, width = 64, height = 36): Buffer {
  const buffer = Buffer.alloc(width * height);
  for (let i = 0; i < buffer.length; i += 1) {
    buffer[i] = (i * 31 + seed * 17) % 256;
  }
  return buffer;
}

describe("ScreenCache frame diff + LRU", () => {
  it("computes a normalized grayscale diff for identical vs changed frames", () => {
    const a = grayFrame(10);
    const b = grayFrame(10);
    const c = grayFrame(240);
    expect(computeGrayscaleDiff(a, b)).toBe(0);
    expect(computeGrayscaleDiff(a, c)).toBeCloseTo((230 / 255), 3);
    expect(computeGrayscaleDiff(null, c)).toBe(1);
    const thumb = toGrayscaleThumbnail(a, 64, 36);
    expect(thumb.length).toBe(64 * 36);
    expect(thumb[0]).toBe(10);
  });

  it("returns unchanged for identical SHA-256 frames and caches the image", () => {
    const cache = new ScreenCache();
    const frame = grayFrame(42);
    const first = cache.processFrame(frame, "image/png", 64, 36);
    expect(first.unchanged).toBe(false);
    expect(first.cacheHit).toBe(false);
    expect(first.imageBase64).toBe(frame.toString("base64"));
    expect(first.mimeType).toBe("image/png");
    expect(first.width).toBe(64);
    expect(first.height).toBe(36);
    expect(first.cacheKey.startsWith(CACHE_KEY_PREFIX)).toBe(true);
    expect(first.cacheKey).toMatch(/^cache:\/\/sha256:[0-9a-f]{64}$/);
    expect(cache.get(first.cacheKey)?.imageBase64).toBe(frame.toString("base64"));

    const second = cache.processFrame(frame, "image/png", 64, 36);
    expect(second.unchanged).toBe(true);
    expect(second.cacheHit).toBe(true);
    expect(second.cacheKey).toBe(first.cacheKey);
    expect(second.diffScore).toBe(0);
    expect(second.imageBase64).toBeUndefined();
  });

  it("suppresses near-identical frames under the diff threshold", () => {
    const cache = new ScreenCache({ diffThreshold: 0.015 });
    const base = grayFrame(100);
    const first = cache.processFrame(base, "image/png", 64, 36);
    const almost = grayFrame(100);
    almost[0] = 104; // tiny pixel change -> far below 1.5%
    const second = cache.processFrame(almost, "image/png", 64, 36);
    expect(second.unchanged).toBe(true);
    expect(second.diffScore).toBeGreaterThan(0);
    expect(second.diffScore).toBeLessThan(0.015);
    expect(second.cacheKey).toBe(first.cacheKey);

    const veryDifferent = grayFrame(240);
    const third = cache.processFrame(veryDifferent, "image/png", 64, 36);
    expect(third.unchanged).toBe(false);
    expect(third.diffScore).toBeGreaterThan(0.015);
    expect(third.imageBase64).toBe(veryDifferent.toString("base64"));
  });

  it("forceFull returns the image even when the frame is unchanged", () => {
    const cache = new ScreenCache();
    const frame = grayFrame(7);
    const first = cache.processFrame(frame, "image/png", 64, 36);
    const forced = cache.processFrame(frame, "image/png", 64, 36, { forceFull: true });
    expect(forced.unchanged).toBe(false);
    expect(forced.imageBase64).toBe(frame.toString("base64"));
    expect(forced.cacheKey).toBe(first.cacheKey);
    expect(forced.cacheHit).toBe(true);

    const fresh = grayFrame(200);
    const freshForced = cache.processFrame(fresh, "image/png", 64, 36, { forceFull: true });
    expect(freshForced.unchanged).toBe(false);
    expect(freshForced.imageBase64).toBe(fresh.toString("base64"));
    expect(freshForced.cacheHit).toBe(false);
  });

  it("bounds the LRU cache at 64 entries and evicts the least recently used", () => {
    const cache = new ScreenCache();
    expect(DEFAULT_MAX_CACHE_ENTRIES).toBe(64);
    expect(cache.maxEntries).toBe(64);

    const keys: string[] = [];
    for (let i = 0; i < 70; i += 1) {
      const frame = patternFrame(i);
      const result = cache.processFrame(frame, "image/png", 64, 36, { forceFull: true });
      keys.push(result.cacheKey);
    }
    expect(cache.size).toBe(64);
    // First 6 entries evicted; latest 64 remain.
    expect(cache.get(keys[0]!)).toBeUndefined();
    expect(cache.get(keys[5]!)).toBeUndefined();
    expect(cache.get(keys[6]!)).toBeDefined();
    expect(cache.get(keys[69]!)).toBeDefined();

    // Touching keys[6] makes it MRU; adding one more evicts keys[7] instead.
    expect(cache.get(keys[6]!)).toBeDefined();
    const extra = cache.processFrame(patternFrame(999), "image/png", 64, 36, { forceFull: true });
    expect(extra.cacheHit).toBe(false);
    expect(cache.size).toBe(64);
    expect(cache.get(keys[6]!)).toBeDefined();
    expect(cache.get(keys[7]!)).toBeUndefined();
  });

  it("clear() empties the cache", () => {
    const cache = new ScreenCache();
    const frame = grayFrame(33);
    const first = cache.processFrame(frame, "image/png", 64, 36);
    expect(cache.size).toBe(1);
    cache.clear();
    expect(cache.size).toBe(0);
    expect(cache.get(first.cacheKey)).toBeUndefined();
    const again = cache.processFrame(frame, "image/png", 64, 36);
    expect(again.unchanged).toBe(false);
  });
});
