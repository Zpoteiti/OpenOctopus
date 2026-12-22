/**
 * Shared helpers for the pure-Node desktop OS adapters. All process execution
 * is argv-only through the injected `ExecRunner`.
 */

import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import type {
  CapturedScreen,
  DesktopAdapterResult,
  DesktopElement,
  ExecFileOptions,
  ExecFileResult,
  ExecRunner,
} from "../types";

export async function safeRun(
  runner: ExecRunner,
  command: string,
  args: string[],
  options?: ExecFileOptions,
): Promise<ExecFileResult | null> {
  try {
    return await runner(command, args, options);
  } catch {
    return null;
  }
}

export function okResult<T>(data?: T): DesktopAdapterResult<T> {
  return data === undefined ? { ok: true } : { ok: true, data };
}

export function errorResult<T = never>(
  error: string,
  reason?: string,
): DesktopAdapterResult<T> {
  return {
    ok: false,
    error,
    ...(reason ? { reason } : {}),
  };
}

export function adapterUnavailable<T = never>(reason: string): DesktopAdapterResult<T> {
  return errorResult<T>("adapter_unavailable", reason);
}

export function parseJsonLoose<T>(text: string): T | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  try {
    return JSON.parse(trimmed) as T;
  } catch {
    // Some helpers print warnings before the JSON payload — take the last line
    // that parses, or the first {...}/[...] block.
    const lines = trimmed.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    for (let i = lines.length - 1; i >= 0; i -= 1) {
      try {
        return JSON.parse(lines[i]!) as T;
      } catch {
        // keep looking
      }
    }
    const start = trimmed.search(/[[{]/);
    if (start >= 0) {
      const open = trimmed[start];
      const close = open === "[" ? "]" : "}";
      const end = trimmed.lastIndexOf(close);
      if (end > start) {
        try {
          return JSON.parse(trimmed.slice(start, end + 1)) as T;
        } catch {
          return null;
        }
      }
    }
    return null;
  }
}

const PASSWORD_ROLE_TOKENS = [
  "password text",
  "password",
  "securetextfield",
  "axsecuretextfield",
  "axsecuretextfieldsubrole",
  "protected",
];

export function isPasswordElement(element: unknown): boolean {
  if (!element || typeof element !== "object") return false;
  const record = element as Record<string, unknown>;
  if (
    record.isPassword === true ||
    record.IsPassword === true ||
    record.password === true ||
    record.secure === true ||
    record.isSecure === true
  ) {
    return true;
  }
  for (const key of ["role", "roleDescription", "subrole", "type", "class", "controlType"]) {
    const value = record[key];
    if (typeof value === "string") {
      const lower = value.toLowerCase();
      if (PASSWORD_ROLE_TOKENS.some((token) => lower.includes(token))) return true;
    }
  }
  if (typeof record.value === "string") {
    const lowerValue = record.value.toLowerCase();
    if (lowerValue.includes("axsecuretextfield")) return true;
  }
  return false;
}

/** Recursively drop password/secure fields from an accessibility tree. */
export function filterPasswordElements(elements: unknown): DesktopElement[] {
  if (!Array.isArray(elements)) return [];
  const filtered: DesktopElement[] = [];
  for (const item of elements) {
    if (!item || typeof item !== "object") continue;
    if (isPasswordElement(item)) continue;
    const record = { ...(item as Record<string, unknown>) };
    if (record.children !== undefined) {
      record.children = filterPasswordElements(record.children);
    }
    filtered.push(record as DesktopElement);
  }
  return filtered;
}

export function pngDimensions(buffer: Buffer): { width: number; height: number } | null {
  if (buffer.length >= 24 && buffer[0] === 0x89 && buffer[1] === 0x50 && buffer[2] === 0x4e) {
    return {
      width: buffer.readUInt32BE(16),
      height: buffer.readUInt32BE(20),
    };
  }
  return null;
}

export function jpegDimensions(buffer: Buffer): { width: number; height: number } | null {
  if (buffer.length < 4 || buffer[0] !== 0xff || buffer[1] !== 0xd8) return null;
  let offset = 2;
  while (offset + 9 < buffer.length) {
    if (buffer[offset] !== 0xff) {
      offset += 1;
      continue;
    }
    const marker = buffer[offset + 1];
    if (marker === undefined) break;
    if (marker >= 0xc0 && marker <= 0xcf && marker !== 0xc4 && marker !== 0xc8 && marker !== 0xcc) {
      const height = buffer.readUInt16BE(offset + 5);
      const width = buffer.readUInt16BE(offset + 7);
      return { width, height };
    }
    const length = buffer.readUInt16BE(offset + 2);
    if (length < 2) break;
    offset += 2 + length;
  }
  return null;
}

export function imageDimensions(
  buffer: Buffer,
  mimeType: string,
): { width: number; height: number } {
  if (mimeType.includes("jpeg") || mimeType.includes("jpg")) {
    return jpegDimensions(buffer) ?? { width: 0, height: 0 };
  }
  return pngDimensions(buffer) ?? jpegDimensions(buffer) ?? { width: 0, height: 0 };
}

export function stripDataUrl(value: string): { base64: string; mimeType?: string } {
  const trimmed = value.trim();
  const match = /^data:([^;]+);base64,(.*)$/s.exec(trimmed);
  if (match) {
    return { base64: match[2] ?? "", mimeType: match[1] };
  }
  return { base64: trimmed };
}

/**
 * Run a capture command that writes to a temp file, then read the image. If a
 * mock runner returns base64 on stdout without creating the file, accept that
 * too (keeps adapters unit-testable without touching the real desktop).
 */
export async function captureToTempFile(
  runner: ExecRunner,
  command: string,
  buildArgs: (tmpPath: string) => string[],
  mimeType = "image/png",
  options?: ExecFileOptions,
): Promise<CapturedScreen | null> {
  let dir: string | null = null;
  try {
    dir = await mkdtemp(path.join(tmpdir(), "ovo-capture-"));
    const file = path.join(dir, mimeType.includes("jpeg") ? "screen.jpg" : "screen.png");
    const result = await safeRun(runner, command, buildArgs(file), options);
    if (!result || result.code !== 0) return null;
    let buffer: Buffer | null = null;
    try {
      buffer = await readFile(file);
    } catch {
      const stdout = stripDataUrl(result.stdout);
      if (stdout.base64.length > 0) {
        buffer = Buffer.from(stdout.base64, "base64");
      }
    }
    if (!buffer || buffer.length === 0) return null;
    const resolvedMime = mimeType.includes("jpeg") ? "image/jpeg" : "image/png";
    const dims = imageDimensions(buffer, resolvedMime);
    return {
      imageBase64: buffer.toString("base64"),
      mimeType: resolvedMime,
      width: dims.width,
      height: dims.height,
    };
  } catch {
    return null;
  } finally {
    if (dir) await rm(dir, { recursive: true, force: true }).catch(() => undefined);
  }
}

export function parseJsonElements(text: string): DesktopElement[] | null {
  const parsed = parseJsonLoose<unknown>(text);
  if (Array.isArray(parsed)) return filterPasswordElements(parsed);
  if (parsed && typeof parsed === "object") {
    const record = parsed as Record<string, unknown>;
    if (Array.isArray(record.elements)) return filterPasswordElements(record.elements);
    if (record.root !== undefined) {
      const rootList = Array.isArray(record.root) ? record.root : [record.root];
      return filterPasswordElements(rootList);
    }
  }
  return null;
}
