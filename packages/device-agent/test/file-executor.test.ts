/** File executor: empty-path normalization, windowed reads, escapes, glob/grep. */

import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { FileExecutor } from "../src/file-executor";
import { PathEscapeError } from "../src/paths";

describe("FileExecutor", () => {
  let root: string;
  let executor: FileExecutor;

  beforeEach(async () => {
    root = await mkdtemp(path.join(tmpdir(), "ovo-fileexec-"));
    await writeFile(path.join(root, "notes.txt"), "line1\nline2\nline3\nline4\nline5\n", "utf-8");
    await writeFile(path.join(root, "alpha.py"), "import os\nprint('a')\n", "utf-8");
    await writeFile(path.join(root, "beta.py"), "print('b')\nos.remove\n", "utf-8");
    await mkdir(path.join(root, "sub"), { recursive: true });
    await writeFile(path.join(root, "sub", "gamma.md"), "# gamma\nimport text\n", "utf-8");
    executor = new FileExecutor(root);
  });

  afterEach(async () => {
    await rm(root, { recursive: true, force: true });
  });

  it("lists the root for empty paths (the v1 500 case)", async () => {
    const empty = await executor.list("");
    const nullPath = await executor.list(null);
    const slash = await executor.list("/");
    expect(empty.length).toBe(4);
    expect(nullPath.map((e) => e.path).sort()).toEqual(empty.map((e) => e.path).sort());
    expect(slash.length).toBe(empty.length);
    expect(empty.every((entry) => entry.path === entry.path.trim())).toBe(true);
  });

  it("lists subdirectories with relative entry paths", async () => {
    const entries = await executor.list("sub");
    expect(entries.map((entry) => entry.path)).toEqual(["gamma.md"]);
    expect(entries[0]?.is_dir).toBe(false);
  });

  it("reads files windowed with 1-indexed pagination", async () => {
    const window = await executor.read("notes.txt", 1, 2);
    expect(window.file_data?.content).toBe("line2\nline3");
    expect(window.start_line).toBe(2);
    expect(window.end_line).toBe(3);
    expect(window.total_lines).toBe(5);
    expect(window.next_offset).toBe(3);
    expect(window.no_lines_requested).toBe(false);

    const tail = await executor.read("notes.txt", 4, 10);
    expect(tail.file_data?.content).toBe("line5");
    expect(tail.next_offset).toBeNull();

    const none = await executor.read("notes.txt", 0, 0);
    expect(noLines(none)).toBe(true);
  });

  it("writes and deletes files (mkdir -p semantics)", async () => {
    const written = await executor.write("deep/nested/out.txt", "hello");
    expect(written.error).toBeNull();
    const readBack = await executor.read("deep/nested/out.txt");
    expect(readBack.file_data?.content).toBe("hello");

    const deleted = await executor.delete("deep/nested/out.txt");
    expect(deleted.error).toBeNull();
    await expect(executor.read("deep/nested/out.txt")).rejects.toThrow();
  });

  it("glob-matches files by pattern and basename", async () => {
    const byExt = await executor.glob("*.py", "");
    expect(byExt.matches.map((m) => m.path).sort()).toEqual(["alpha.py", "beta.py"]);

    const byName = await executor.glob("gamma.md", "sub");
    expect(byName.matches.map((m) => m.path)).toEqual(["gamma.md"]);

    const recursive = await executor.glob("**/*.md", "");
    expect(recursive.matches.map((m) => m.path)).toEqual([path.join("sub", "gamma.md")]);
  });

  it("greps files with case control and max_count truncation", async () => {
    const found = await executor.grep("import", "", null, 10, false);
    expect(found.matches.length).toBe(2);
    expect(found.matches.map((m) => m.path).sort()).toEqual(["alpha.py", "sub/gamma.md"]);
    expect(found.matches.every((m) => m.line >= 1)).toBe(true);

    const caseInsensitive = await executor.grep("IMPORT", "", null, 10, true);
    expect(caseInsensitive.matches.length).toBe(2);

    const truncated = await executor.grep("print", "", null, 1, false);
    expect(truncated.matches.length).toBe(1);
    expect(truncated.truncated).toBe(true);
  });

  it("rejects paths that escape the root", async () => {
    await expect(executor.list("..")).rejects.toThrow(PathEscapeError);
    await expect(executor.read("../../etc/passwd")).rejects.toThrow(PathEscapeError);
  });
});

function noLines(result: { no_lines_requested: boolean }): boolean {
  return result.no_lines_requested;
}