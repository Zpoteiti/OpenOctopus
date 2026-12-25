/**
 * Local file executor — the device-side implementation of the v4 file ops.
 * Pure Node (`fs/promises` + `path`), zero Electron/X11 dependencies, so the
 * Electron desktop and the headless Linux CLI share it 100%.
 *
 * Iron law: every path funnels through `normalizeRelativePath` (empty path ->
 * root "."), and resolved paths can never escape the device root.
 */

import { promises as fs } from "node:fs";
import path from "node:path";

import { formatExcelSummaryMarkdown, summarizeExcelFile } from "./excel-summary";
import { normalizeRelativePath, PathEscapeError } from "./paths";

const EXCEL_EXTS = new Set([".xlsx", ".xlsm"]);
const SERVER_PARSED_BINARY_EXTS = new Set([".pdf", ".docx", ".pptx", ".doc", ".xls"]);
/** OpenCode-aligned 20 MiB cap for inline binary document transfers to server MarkItDown. */
export const MAX_BINARY_READ_BYTES = 20 * 1024 * 1024;

export interface FileEntry {
  path: string;
  is_dir: boolean;
  size: number;
  modified_at: string;
}

export interface FileReadResult {
  file_data: { content: string; encoding: string } | null;
  start_line?: number;
  end_line?: number;
  total_lines?: number;
  next_offset?: number | null;
  no_lines_requested: boolean;
}

export interface FileWriteResult {
  path: string;
  error: string | null;
}

export interface GlobMatch {
  path: string;
  size: number;
  modified_at: string;
}

export interface GrepMatch {
  path: string;
  line: number;
  text: string;
}

const MAX_LIST_ENTRIES = 500;
const MAX_WALK_ENTRIES = 5000;

export class FileExecutor {
  readonly root: string;

  constructor(root: string) {
    this.root = path.resolve(root);
  }

  /** Normalize + resolve a path inside the device root (escape-safe). */
  resolve(rawPath: string | null | undefined): string {
    const normalized = normalizeRelativePath(rawPath);
    if (normalized === ".") return this.root;
    const candidate = path.resolve(this.root, normalized);
    if (candidate !== this.root && !candidate.startsWith(this.root + path.sep)) {
      throw new PathEscapeError(String(rawPath));
    }
    return candidate;
  }

  /** Async escape-safe resolution that also blocks symlink escapes via realpath. */
  async resolveAsync(rawPath: string | null | undefined): Promise<string> {
    const candidate = this.resolve(rawPath);
    const realRoot = await fs.realpath(this.root).catch(() => this.root);
    let probe = candidate;
    while (true) {
      try {
        const realProbe = await fs.realpath(probe);
        if (realProbe !== realRoot && !realProbe.startsWith(realRoot + path.sep)) {
          throw new PathEscapeError(String(rawPath));
        }
        break;
      } catch (err) {
        if (err instanceof PathEscapeError) throw err;
        const parent = path.dirname(probe);
        if (parent === probe) break;
        probe = parent;
      }
    }
    return candidate;
  }

  async list(rawPath: string | null | undefined): Promise<FileEntry[]> {
    const target = await this.resolveAsync(rawPath);
    const entries: FileEntry[] = [];
    for (const child of await fs.readdir(target, { withFileTypes: true })) {
      if (child.isSymbolicLink()) continue;
      const stat = await fs.lstat(path.join(target, child.name));
      if (stat.isSymbolicLink()) continue;
      entries.push({
        path: child.name,
        is_dir: stat.isDirectory(),
        size: stat.size,
        modified_at: stat.mtime.toISOString(),
      });
      if (entries.length >= MAX_LIST_ENTRIES) break;
    }
    entries.sort((a, b) => a.path.localeCompare(b.path));
    return entries;
  }

  async read(
    rawPath: string | null | undefined,
    offset = 0,
    limit = 2000,
  ): Promise<FileReadResult> {
    const target = await this.resolveAsync(rawPath);
    const ext = path.extname(target).toLowerCase();

    // Excel (.xlsx/.xlsm): summarize locally using exceljs (automatically
    // switches to ExcelJS.stream.xlsx.WorkbookReader for >=5 MiB files so huge
    // spreadsheets never OOM the client or flood NATS).
    if (EXCEL_EXTS.has(ext)) {
      const summary = await summarizeExcelFile(target, 50);
      const markdown = formatExcelSummaryMarkdown(summary);
      return this.pageText(markdown, offset, limit);
    }

    // Other binary Office/PDF documents: ship raw bytes (<=20 MiB) as base64
    // so the server parses them with MarkItDown — zero Python bundled on device.
    if (SERVER_PARSED_BINARY_EXTS.has(ext)) {
      const stat = await fs.stat(target);
      if (stat.size > MAX_BINARY_READ_BYTES) {
        const sizeMb = (stat.size / (1024 * 1024)).toFixed(1);
        const guidance =
          `[File too large for inline document parsing: ${sizeMb} MiB > 20 MiB limit (${path.basename(target)}). ` +
          "Use `execute` with `target_device` to inspect, slice, or convert this file locally on the device.]";
        return this.pageText(guidance, offset, limit);
      }
      const raw = await fs.readFile(target);
      return {
        file_data: { content: raw.toString("base64"), encoding: "base64" },
        start_line: 1,
        end_line: 1,
        total_lines: 1,
        next_offset: null,
        no_lines_requested: false,
      };
    }

    const text = await fs.readFile(target, "utf-8");
    return this.pageText(text, offset, limit);
  }

  private pageText(text: string, offset: number, limit: number): FileReadResult {
    // Python `splitlines()` parity with the server contract: a trailing
    // newline does NOT produce an empty final line.
    const lines = splitLines(text);
    const total = lines.length;
    if (limit === 0) {
      return { file_data: null, no_lines_requested: true };
    }
    const selected = lines.slice(offset, offset + limit);
    if (selected.length === 0) {
      return { file_data: null, no_lines_requested: false };
    }
    const nextOffset = offset + selected.length < total ? offset + selected.length : null;
    return {
      file_data: { content: selected.join("\n"), encoding: "utf-8" },
      start_line: offset + 1,
      end_line: offset + selected.length,
      total_lines: total,
      next_offset: nextOffset,
      no_lines_requested: false,
    };
  }

  async write(rawPath: string | null | undefined, content: string): Promise<FileWriteResult> {
    const normalized = normalizeRelativePath(rawPath);
    const target = await this.resolveAsync(rawPath);
    try {
      await fs.mkdir(path.dirname(target), { recursive: true });
      await fs.writeFile(target, content, "utf-8");
      return { path: normalized, error: null };
    } catch (error) {
      return { path: normalized, error: errorMessage(error) };
    }
  }

  async delete(rawPath: string | null | undefined): Promise<FileWriteResult> {
    const normalized = normalizeRelativePath(rawPath);
    const target = await this.resolveAsync(rawPath);
    try {
      const stat = await fs.stat(target);
      if (stat.isDirectory()) {
        await fs.rm(target, { recursive: true });
      } else {
        await fs.unlink(target);
      }
      return { path: normalized, error: null };
    } catch (error) {
      return { path: normalized, error: errorMessage(error) };
    }
  }

  async glob(pattern: string, rawPath: string | null | undefined): Promise<{
    matches: GlobMatch[];
    truncated: boolean;
  }> {
    const base = await this.resolveAsync(rawPath ?? ".");
    const matcher = compileGlob(pattern);
    const matches: GlobMatch[] = [];
    let truncated = false;
    let visited = 0;
    await walk(base, async (candidate, relative) => {
      visited += 1;
      if (visited > MAX_WALK_ENTRIES) {
        truncated = true;
        return false;
      }
      const stat = await fs.lstat(candidate);
      if (stat.isSymbolicLink() || !stat.isFile()) return true;
      if (matcher(relative) || matcher(path.basename(candidate))) {
        matches.push({
          path: relative,
          size: stat.size,
          modified_at: stat.mtime.toISOString(),
        });
      }
      return true;
    });
    matches.sort((a, b) => a.path.localeCompare(b.path));
    return { matches, truncated };
  }

  async grep(
    pattern: string,
    rawPath: string | null | undefined,
    globPattern: string | null | undefined,
    maxCount: number,
    ignoreCase: boolean,
  ): Promise<{ matches: GrepMatch[]; truncated: boolean }> {
    const base = await this.resolveAsync(rawPath ?? ".");
    const regex = new RegExp(pattern, ignoreCase ? "i" : "");
    const pathMatcher = globPattern ? compileGlob(globPattern) : null;
    const matches: GrepMatch[] = [];
    let truncated = false;
    let visited = 0;
    await walk(base, async (candidate, relative) => {
      visited += 1;
      if (visited > MAX_WALK_ENTRIES) {
        truncated = true;
        return false;
      }
      const stat = await fs.lstat(candidate);
      if (stat.isSymbolicLink() || !stat.isFile()) return true;
      if (stat.size > 2 * 1024 * 1024) return true;
      if (pathMatcher && !pathMatcher(relative)) return true;
      const rawBuf = await fs.readFile(candidate);
      if (rawBuf.subarray(0, 8192).includes(0)) return true;
      const text = rawBuf.toString("utf-8");
      const lines = splitLines(text);
      for (let index = 0; index < lines.length; index += 1) {
        if (regex.test(lines[index])) {
          matches.push({ path: relative, line: index + 1, text: lines[index] });
          if (matches.length >= maxCount) {
            truncated = true;
            return false; // stop the whole walk: max_count is a hard cap
          }
        }
      }
      return true;
    });
    return { matches, truncated };
  }
}

/** Minimal glob compiler supporting `*` and `**` (the v4 surface needs no more). */
function compileGlob(pattern: string): (candidate: string) => boolean {
  const escaped = pattern
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*\*/g, "§DOUBLE§")
    .replace(/\*/g, "[^/]*")
    .replace(/§DOUBLE§/g, ".*");
  const regex = new RegExp(`^${escaped}$`);
  return (candidate: string) => regex.test(candidate);
}

/**
 * Abortable recursive walk. The visitor returns `false` to STOP the entire
 * walk (max_count hard caps, walk-entry budgets) — a plain `return` inside a
 * visitor only skips one file, which let matches pile up past the cap.
 */
async function walk(
  root: string,
  visit: (candidate: string, relative: string) => Promise<boolean>,
): Promise<void> {
  async function recurse(directory: string): Promise<boolean> {
    let children: string[];
    try {
      children = await fs.readdir(directory);
    } catch {
      return true;
    }
    for (const child of children.sort()) {
      const candidate = path.join(directory, child);
      const relative = path.relative(root, candidate);
      const keepGoing = await visit(candidate, relative);
      if (!keepGoing) return false;
      const stat = await fs.lstat(candidate).catch(() => null);
      if (stat && !stat.isSymbolicLink() && stat.isDirectory()) {
        const deeper = await recurse(candidate);
        if (!deeper) return false;
      }
    }
    return true;
  }
  await recurse(root);
}

/** Python `splitlines()` parity: split on \r\n / \r / \n; no trailing empty. */
function splitLines(text: string): string[] {
  const lines = text.split(/\r\n|\r|\n/);
  if (lines.length > 0 && lines[lines.length - 1] === "") {
    lines.pop();
  }
  return lines;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export { PathEscapeError };