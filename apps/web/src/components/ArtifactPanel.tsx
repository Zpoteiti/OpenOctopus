/**
 * Artifacts side preview panel: Markdown / sandboxed iframe HTML / Mermaid /
 * SVG / syntax-highlighted code + one-click download. Renders ONE artifact at
 * a time; plain content without artifacts falls back to Markdown preview.
 */

import DOMPurify from "dompurify";
import hljs from "highlight.js";
import { useEffect, useMemo, useRef, useState } from "react";

import { renderMarkdown } from "../lib/markdown";
import type { Artifact } from "../lib/artifacts";
import { downloadArtifact, extractArtifacts } from "../lib/artifacts";
import { useI18n } from "../lib/i18n";

export function ArtifactPanel({
  content,
  artifacts: provided,
  onClose,
}: {
  content: string;
  artifacts?: Artifact[];
  onClose: () => void;
}) {
  const { t } = useI18n();
  const artifacts = useMemo(
    () => provided ?? extractArtifacts(content),
    [provided, content],
  );
  const [activeIndex, setActiveIndex] = useState(0);
  const active = artifacts[activeIndex];

  useEffect(() => {
    setActiveIndex(0);
  }, [content, provided]);

  const closeHandler = useRef(onClose);
  closeHandler.current = onClose;

  return (
    <aside
      data-testid="artifact-panel"
      className="flex h-full w-full flex-col border-l border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-900"
    >
      <div className="flex items-center justify-between border-b border-slate-200 px-3 py-2 dark:border-slate-700">
        <span className="text-sm font-semibold text-slate-700 dark:text-slate-200">
          {t("chat.artifacts")}
        </span>
        <div className="flex items-center gap-2">
          {active && (
            <button
              type="button"
              data-testid="artifact-download"
              onClick={() => downloadArtifact(active)}
              className="rounded bg-brand-600 px-2 py-1 text-xs text-white hover:bg-brand-700"
            >
              {t("chat.download")}
            </button>
          )}
          <button
            type="button"
            data-testid="artifact-close"
            onClick={closeHandler.current}
            className="rounded px-2 py-1 text-xs text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            {t("chat.closePanel")} ✕
          </button>
        </div>
      </div>

      {artifacts.length > 1 && (
        <div className="flex flex-wrap gap-1 border-b border-slate-200 px-3 py-2 dark:border-slate-700">
          {artifacts.map((artifact, index) => (
            <button
              key={artifact.id}
              type="button"
              data-testid={`artifact-tab-${index}`}
              onClick={() => setActiveIndex(index)}
              className={
                index === activeIndex
                  ? "rounded bg-brand-600 px-2 py-0.5 text-xs text-white"
                  : "rounded bg-slate-100 px-2 py-0.5 text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300"
              }
            >
              {artifact.kind}
              {artifact.language ? `:${artifact.language}` : ""} #{index + 1}
            </button>
          ))}
        </div>
      )}

      <div className="flex-1 overflow-auto p-3" data-testid="artifact-preview">
        {active ? <ArtifactPreview artifact={active} /> : <MarkdownPreview content={content} />}
      </div>
    </aside>
  );
}

export function ArtifactPreview({ artifact }: { artifact: Artifact }) {
  switch (artifact.kind) {
    case "markdown":
      return <MarkdownPreview content={artifact.content} />;
    case "html":
      return (
        <iframe
          data-testid="artifact-iframe"
          title="artifact-html"
          sandbox="allow-scripts"
          srcDoc={DOMPurify.sanitize(artifact.content)}
          className="h-[70vh] w-full rounded-lg border border-slate-200 bg-white dark:border-slate-700"
        />
      );
    case "svg":
      return (
        <div
          data-testid="artifact-svg"
          className="ovo-svg"
          dangerouslySetInnerHTML={{ __html: DOMPurify.sanitize(artifact.content) }}
        />
      );
    case "mermaid":
      return <MermaidPreview content={artifact.content} />;
    case "code":
    default:
      return <CodePreview content={artifact.content} language={artifact.language} />;
  }
}

function MarkdownPreview({ content }: { content: string }) {
  return (
    <div
      data-testid="artifact-markdown"
      className="ovo-md prose-sm text-sm text-slate-800 dark:text-slate-100"
      dangerouslySetInnerHTML={{ __html: renderMarkdown(content) }}
    />
  );
}

function CodePreview({ content, language }: { content: string; language?: string }) {
  const highlighted = useMemo(() => {
    try {
      if (language) return hljs.highlight(content, { language }).value;
      return hljs.highlightAuto(content).value;
    } catch {
      return null;
    }
  }, [content, language]);

  return (
    <div data-testid="artifact-code" className="ovo-code">
      <pre className="rounded-lg bg-slate-900 p-3 text-xs text-slate-100">
        {highlighted ? (
          <code dangerouslySetInnerHTML={{ __html: highlighted }} />
        ) : (
          <code>{content}</code>
        )}
      </pre>
    </div>
  );
}

/** Mermaid renders best-effort; any environment failure degrades to code view. */
function MermaidPreview({ content }: { content: string }) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const render = async () => {
      try {
        const mermaid = (await import("mermaid")).default;
        mermaid.initialize({ startOnLoad: false, securityLevel: "strict" });
        const { svg } = await mermaid.render(`ovo-mermaid-${Date.now()}`, content);
        if (!cancelled && containerRef.current) {
          containerRef.current.innerHTML = DOMPurify.sanitize(svg, {
            USE_PROFILES: { svg: true, svgFilters: true },
          });
        }
      } catch {
        if (!cancelled) setFailed(true);
      }
    };
    void render();
    return () => {
      cancelled = true;
    };
  }, [content]);

  if (failed) {
    return (
      <div data-testid="artifact-mermaid-fallback">
        <CodePreview content={content} language="mermaid" />
      </div>
    );
  }
  return (
    <div
      data-testid="artifact-mermaid"
      ref={containerRef}
      className="ovo-mermaid"
    />
  );
}