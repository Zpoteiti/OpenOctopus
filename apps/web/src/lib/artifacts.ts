/** Artifact extraction + kind detection for the side preview panel. */

import { marked, type Token, type Tokens } from "marked";

export type ArtifactKind = "markdown" | "html" | "mermaid" | "svg" | "code";

export interface Artifact {
  id: string;
  kind: ArtifactKind;
  language?: string;
  content: string;
}

export function detectKind(language: string | undefined, content: string): ArtifactKind {
  const lang = (language ?? "").toLowerCase();
  if (lang === "html" || lang === "htm") return "html";
  if (lang === "mermaid" || lang === "mmd") return "mermaid";
  if (lang === "svg") return "svg";
  if (lang === "markdown" || lang === "md") return "markdown";
  if (lang) return "code";
  const trimmed = content.trimStart().toLowerCase();
  if (trimmed.startsWith("<!doctype html") || trimmed.startsWith("<html")) return "html";
  if (trimmed.startsWith("<svg")) return "svg";
  return "code";
}

/**
 * Extract every artifact from a message: fenced code blocks parsed via the
 * ``marked`` Markdown AST first (correctly handling nested fences, tilde
 * fences, and non-word language tags like ``c++``), then the whole content as
 * a single artifact when it is a standalone HTML/SVG document (no fences).
 */
export function extractArtifacts(content: string): Artifact[] {
  const artifacts: Artifact[] = [];
  let index = 0;

  const tokens = marked.lexer(content);
  marked.walkTokens(tokens, (token: Token) => {
    if (token.type !== "code") return;
    const codeToken = token as Tokens.Code;
    if (codeToken.codeBlockStyle === "indented") return;
    const rawLang = codeToken.lang?.trim();
    const language = rawLang ? rawLang.split(/\s+/)[0] : undefined;
    artifacts.push({
      id: `artifact-${index++}`,
      kind: detectKind(language, codeToken.text),
      language,
      content: codeToken.text,
    });
  });

  if (artifacts.length === 0) {
    const trimmed = content.trim();
    const lower = trimmed.toLowerCase();
    if (
      lower.startsWith("<!doctype html") ||
      lower.startsWith("<html") ||
      lower.startsWith("<svg")
    ) {
      artifacts.push({
        id: `artifact-${index++}`,
        kind: detectKind(undefined, trimmed),
        content: trimmed,
      });
    }
  }
  return artifacts;
}

/** Trigger a browser download of one artifact (one-click download). */
export function downloadArtifact(artifact: Artifact): void {
  const extensions: Record<ArtifactKind, string> = {
    markdown: "md",
    html: "html",
    mermaid: "mmd",
    svg: "svg",
    code: artifact.language ?? "txt",
  };
  const blob = new Blob([artifact.content], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = `${artifact.id}.${extensions[artifact.kind]}`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}
