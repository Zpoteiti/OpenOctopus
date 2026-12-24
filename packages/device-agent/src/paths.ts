/**
 * Path normalization — the TypeScript mirror of the server's
 * `ovo_server.services.file_paths.normalize_relative_path` (iron law:
 * `""` / `null` / `"/"` / `"."` all mean the root `"."`; v1's classic
 * empty-path failure is structurally impossible on every v2 surface).
 */

export class PathEscapeError extends Error {
  readonly path: string;

  constructor(path: string) {
    super(`path escapes the root: ${JSON.stringify(path)}`);
    this.path = path;
    this.name = "PathEscapeError";
  }
}

/** Normalize a user-supplied path to a safe relative path. */
export function normalizeRelativePath(path: string | null | undefined): string {
  if (path === null || path === undefined) return ".";
  if (path.includes("\0")) throw new PathEscapeError(path);
  const cleaned = path.trim().replace(/\\/g, "/");
  if (!cleaned) return ".";
  if (/^[A-Za-z]:/.test(cleaned) || cleaned.startsWith("//")) {
    throw new PathEscapeError(path);
  }

  const stripped = cleaned.replace(/^\/+/, "");
  if (!stripped) return ".";

  const stack: string[] = [];
  for (const part of stripped.split("/")) {
    if (part === "" || part === ".") continue;
    if (part === "..") {
      if (stack.length === 0) throw new PathEscapeError(path);
      stack.pop();
      continue;
    }
    stack.push(part);
  }
  return stack.length > 0 ? stack.join("/") : ".";
}