/**
 * Screen frame cache + 64x36 grayscale frame-diff detector.
 *
 * Pure Node: no image codecs or native addons. Raw pixel buffers (grayscale,
 * RGB, or RGBA) are downsampled into a tiny luminance thumbnail; encoded image
 * bytes fall back to a deterministic byte-resampled thumbnail, so identical
 * frames always hash identically and visually similar frames stay under the
 * diff threshold.
 */

import { createHash } from "node:crypto";

export const THUMB_WIDTH = 64;
export const THUMB_HEIGHT = 36;
export const DEFAULT_DIFF_THRESHOLD = 0.015;
export const DEFAULT_MAX_CACHE_ENTRIES = 64;
export const CACHE_KEY_PREFIX = "cache://sha256:";

export interface ProcessFrameOptions {
  diffThreshold?: number;
  forceFull?: boolean;
}

export interface CachedFrame {
  cacheKey: string;
  imageBase64: string;
  mimeType: string;
  width: number;
  height: number;
  thumbnail: Uint8Array;
  createdAt: number;
}

export interface ProcessFrameResult {
  unchanged: boolean;
  cacheKey: string;
  diffScore: number;
  imageBase64?: string;
  mimeType?: string;
  width?: number;
  height?: number;
  cacheHit: boolean;
}

export interface ScreenCacheOptions {
  maxEntries?: number;
  diffThreshold?: number;
}

function clampByte(value: number): number {
  return value < 0 ? 0 : value > 255 ? 255 : Math.round(value);
}

/**
 * Convert an arbitrary frame buffer into a 64x36 grayscale thumbnail.
 * Supports raw grayscale (w*h), RGB (w*h*3), RGBA (w*h*4), and a fallback
 * byte-resample for encoded image containers.
 */
export function toGrayscaleThumbnail(
  buffer: Buffer | Uint8Array,
  width?: number,
  height?: number,
): Uint8Array {
  const out = new Uint8Array(THUMB_WIDTH * THUMB_HEIGHT);
  if (!buffer || buffer.length === 0) return out;

  const src = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  const w = width && width > 0 ? Math.floor(width) : 0;
  const h = height && height > 0 ? Math.floor(height) : 0;

  let channels = 0;
  if (w > 0 && h > 0) {
    const pixels = w * h;
    if (src.length >= pixels * 4 && src.length < pixels * 4 + 4) channels = 4;
    else if (src.length >= pixels * 3 && src.length < pixels * 3 + 3) channels = 3;
    else if (src.length >= pixels) channels = 1;
  } else if (src.length === THUMB_WIDTH * THUMB_HEIGHT) {
    channels = 1;
  }

  if (channels > 0 && w > 0 && h > 0) {
    for (let ty = 0; ty < THUMB_HEIGHT; ty += 1) {
      const sy = Math.min(h - 1, Math.floor((ty * h) / THUMB_HEIGHT));
      for (let tx = 0; tx < THUMB_WIDTH; tx += 1) {
        const sx = Math.min(w - 1, Math.floor((tx * w) / THUMB_WIDTH));
        const index = (sy * w + sx) * channels;
        if (channels === 1) {
          out[ty * THUMB_WIDTH + tx] = src[index] ?? 0;
        } else {
          const r = src[index] ?? 0;
          const g = src[index + 1] ?? 0;
          const b = src[index + 2] ?? 0;
          out[ty * THUMB_WIDTH + tx] = clampByte(0.299 * r + 0.587 * g + 0.114 * b);
        }
      }
    }
    return out;
  }

  if (src.length === THUMB_WIDTH * THUMB_HEIGHT) {
    out.set(src);
    return out;
  }

  // Fallback: uniform resample of the byte stream into the thumbnail.
  for (let i = 0; i < out.length; i += 1) {
    const index = Math.min(src.length - 1, Math.floor((i * src.length) / out.length));
    out[i] = src[index] ?? 0;
  }
  return out;
}

/**
 * Mean absolute luminance difference between two frames, normalized to 0..1.
 * Identical frames return 0; completely different frames return 1.
 */
export function computeGrayscaleDiff(
  previous: Buffer | Uint8Array | null | undefined,
  next: Buffer | Uint8Array | null | undefined,
  width?: number,
  height?: number,
): number {
  if (!previous || !next) return 1;
  if (previous.length === 0 || next.length === 0) return 1;
  if (
    previous.length === next.length &&
    Buffer.isBuffer(previous) &&
    Buffer.isBuffer(next) &&
    previous.equals(next)
  ) {
    return 0;
  }
  const a = toGrayscaleThumbnail(previous, width, height);
  const b = toGrayscaleThumbnail(next, width, height);
  let total = 0;
  for (let i = 0; i < a.length; i += 1) {
    total += Math.abs((a[i] ?? 0) - (b[i] ?? 0));
  }
  return total / (a.length * 255);
}

export class ScreenCache {
  readonly maxEntries: number;
  readonly diffThreshold: number;

  private readonly entries = new Map<string, CachedFrame>();
  private lastFrameKey: string | null = null;

  constructor(options: ScreenCacheOptions = {}) {
    this.maxEntries = Math.max(1, options.maxEntries ?? DEFAULT_MAX_CACHE_ENTRIES);
    this.diffThreshold = options.diffThreshold ?? DEFAULT_DIFF_THRESHOLD;
  }

  get size(): number {
    return this.entries.size;
  }

  keys(): string[] {
    return [...this.entries.keys()];
  }

  clear(): void {
    this.entries.clear();
    this.lastFrameKey = null;
  }

  /** LRU lookup: a hit moves the entry to most-recently-used. */
  get(cacheKey: string): CachedFrame | undefined {
    const entry = this.entries.get(cacheKey);
    if (!entry) return undefined;
    this.entries.delete(cacheKey);
    this.entries.set(cacheKey, entry);
    return entry;
  }

  processFrame(
    rawBuffer: Buffer | Uint8Array,
    mimeType: string,
    width: number,
    height: number,
    options: ProcessFrameOptions = {},
  ): ProcessFrameResult {
    const buffer = Buffer.isBuffer(rawBuffer) ? rawBuffer : Buffer.from(rawBuffer);
    const cacheKey = `${CACHE_KEY_PREFIX}${createHash("sha256").update(buffer).digest("hex")}`;
    const threshold = options.diffThreshold ?? this.diffThreshold;
    const forceFull = options.forceFull === true;
    const thumbnail = toGrayscaleThumbnail(buffer, width, height);

    const previous = this.lastFrameKey ? this.entries.get(this.lastFrameKey) : undefined;
    const diffScore = previous ? diffThumbnails(previous.thumbnail, thumbnail) : 1;

    if (forceFull) {
      const existing = this.get(cacheKey);
      if (existing) {
        this.lastFrameKey = cacheKey;
        return {
          unchanged: false,
          cacheKey,
          diffScore,
          imageBase64: existing.imageBase64,
          mimeType: existing.mimeType,
          width: existing.width,
          height: existing.height,
          cacheHit: true,
        };
      }
      const entry = this.store(cacheKey, buffer, mimeType, width, height, thumbnail);
      this.lastFrameKey = cacheKey;
      return {
        unchanged: false,
        cacheKey,
        diffScore,
        imageBase64: entry.imageBase64,
        mimeType: entry.mimeType,
        width: entry.width,
        height: entry.height,
        cacheHit: false,
      };
    }

    const exact = this.get(cacheKey);
    if (exact) {
      this.lastFrameKey = cacheKey;
      return {
        unchanged: true,
        cacheKey,
        diffScore: previous ? diffScore : 0,
        cacheHit: true,
      };
    }

    if (previous && diffScore < threshold) {
      return {
        unchanged: true,
        cacheKey: previous.cacheKey,
        diffScore,
        cacheHit: true,
      };
    }

    const entry = this.store(cacheKey, buffer, mimeType, width, height, thumbnail);
    this.lastFrameKey = cacheKey;
    return {
      unchanged: false,
      cacheKey,
      diffScore,
      imageBase64: entry.imageBase64,
      mimeType: entry.mimeType,
      width: entry.width,
      height: entry.height,
      cacheHit: false,
    };
  }

  private store(
    cacheKey: string,
    buffer: Buffer,
    mimeType: string,
    width: number,
    height: number,
    thumbnail: Uint8Array,
  ): CachedFrame {
    const entry: CachedFrame = {
      cacheKey,
      imageBase64: buffer.toString("base64"),
      mimeType,
      width,
      height,
      thumbnail,
      createdAt: Date.now(),
    };
    if (this.entries.has(cacheKey)) {
      this.entries.delete(cacheKey);
    }
    this.entries.set(cacheKey, entry);
    while (this.entries.size > this.maxEntries) {
      const oldest = this.entries.keys().next().value as string | undefined;
      if (oldest === undefined) break;
      this.entries.delete(oldest);
      if (this.lastFrameKey === oldest) this.lastFrameKey = null;
    }
    return entry;
  }
}

function diffThumbnails(a: Uint8Array, b: Uint8Array): number {
  if (a.length !== b.length || a.length === 0) return 1;
  let total = 0;
  for (let i = 0; i < a.length; i += 1) {
    total += Math.abs((a[i] ?? 0) - (b[i] ?? 0));
  }
  return total / (a.length * 255);
}
