/**
 * MCP & Skills page (v2.2) — two tabs:
 *
 * - **MCP Servers**: personal remote HTTPS/SSE + paired device-local MCPs
 *   (org-shared `server` tier MCPs live in Organizations → Shared MCP).
 * - **Skills & Packs**: renders `skill.content` so built-in skills show their
 *   instructions. Single-file skills render clean expandable Markdown;
 *   skills carrying `files.length > 1` render a recursive nested tree
 *   (SKILL.md entry + references/…) beside the content viewer.
 */

import { useCallback, useEffect, useMemo, useState } from "react";

import { IconChevronRight } from "../components/Icons";
import { McpServerManager } from "../components/McpServerManager";
import { api } from "../lib/api";
import { useI18n } from "../lib/i18n";
import { renderMarkdown } from "../lib/markdown";
import type { Device, SkillItem } from "../lib/types";
import { useTeams } from "../state/teams";

export function McpPage() {
  const { t } = useI18n();
  const [tab, setTab] = useState<"servers" | "skills">("servers");

  return (
    <div className="h-full overflow-auto" data-testid="mcp-page">
      <div className="mx-auto w-full max-w-5xl px-4 py-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-base font-semibold" style={{ color: "var(--ink-primary)" }}>
            {t("nav.mcp")}
          </h2>
          <div className="flex gap-1" role="tablist" aria-label={t("nav.mcp")}>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "servers"}
              data-testid="mcp-tab-servers"
              onClick={() => setTab("servers")}
              className="ovo-btn text-xs"
              style={
                tab === "servers"
                  ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                  : undefined
              }
            >
              {t("mcp.servers")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "skills"}
              data-testid="mcp-tab-skills"
              onClick={() => setTab("skills")}
              className="ovo-btn text-xs"
              style={
                tab === "skills"
                  ? { backgroundColor: "var(--accent-soft)", borderColor: "var(--accent)", color: "var(--accent-ink)" }
                  : undefined
              }
            >
              {t("mcp.skills")}
            </button>
          </div>
        </div>

        {tab === "servers" ? <ServersTab /> : <SkillsTab />}
      </div>
    </div>
  );
}

function ServersTab() {
  const { t } = useI18n();
  const { teams, activeTeam } = useTeams();
  const personalTeam = teams.find((team) => team.is_personal) ?? activeTeam;
  const [devices, setDevices] = useState<Device[]>([]);

  const refreshDevices = useCallback(async () => {
    try {
      const list = await api.listMyDevices();
      setDevices(Array.isArray(list) ? list : []);
      return;
    } catch {
      // Fallback below.
    }
    if (!personalTeam) return;
    try {
      const list = await api.listDevices(personalTeam.id);
      setDevices(Array.isArray(list) ? list : []);
    } catch {
      setDevices([]);
    }
  }, [personalTeam]);

  useEffect(() => {
    void refreshDevices();
  }, [refreshDevices]);

  return (
    <>
      <p className="mb-3 text-xs" style={{ color: "var(--ink-muted)" }}>
        {t("mcp.notice")}{" "}
        {t("mcp.personalOrgHint")}{" "}
        <a href="#/organizations" style={{ color: "var(--accent-ink)" }}>
          {t("nav.organizations")}
        </a>
      </p>
      {personalTeam && (
        <McpServerManager
          mode="personal"
          teamId={personalTeam.id}
          canManage
          devices={devices}
        />
      )}
    </>
  );
}

// -- skills ----------------------------------------------------------------------

function skillBody(skill: SkillItem): string {
  return skill.content ?? "";
}

interface SkillTreeNode {
  name: string;
  children: SkillTreeNode[];
  file?: NonNullable<SkillItem["files"]>[number];
}

function buildSkillTree(
  files: NonNullable<SkillItem["files"]>,
): SkillTreeNode {
  const root: SkillTreeNode = { name: "", children: [] };
  for (const file of files) {
    const segments = file.relative_path.split("/").filter(Boolean);
    let cursor = root;
    for (const segment of segments.slice(0, -1)) {
      let next = cursor.children.find((child) => child.name === segment);
      if (!next) {
        next = { name: segment, children: [] };
        cursor.children.push(next);
      }
      cursor = next;
    }
    const leafName = segments[segments.length - 1] ?? file.relative_path;
    cursor.children.push({ name: leafName, children: [], file });
  }
  // Directories first, then files — stable alphabetical order.
  const sort = (node: SkillTreeNode) => {
    node.children.sort((a, b) => {
      const aDir = a.children.length > 0 ? 0 : 1;
      const bDir = b.children.length > 0 ? 0 : 1;
      if (aDir !== bDir) return aDir - bDir;
      return a.name.localeCompare(b.name);
    });
    node.children.forEach(sort);
  };
  sort(root);
  return root;
}

function SkillFileTree({
  node,
  selectedPath,
  onSelect,
}: {
  node: SkillTreeNode;
  selectedPath: string | null;
  onSelect: (path: string) => void;
}) {
  return (
    <ul className="m-0 list-none p-0 text-xs">
      {node.children.map((child) => (
        <li key={child.file?.path ?? child.name} className="mt-0.5">
          {child.file ? (
            <button
              type="button"
              data-testid={`skill-file-node-${child.file.path}`}
              onClick={() => onSelect(child.file?.path ?? "")}
              className="flex w-full items-center gap-1.5 rounded px-1.5 py-0.5 text-left"
              style={{
                background: "transparent",
                border: "none",
                cursor: "pointer",
                color:
                  selectedPath === child.file.path
                    ? "var(--accent-ink)"
                    : "var(--ink-secondary)",
                fontWeight: selectedPath === child.file.path ? 600 : 400,
              }}
            >
              <span aria-hidden>📄</span>
              <span className="truncate font-mono">{child.name}</span>
              {child.file.is_entry && (
                <span className="ovo-badge shrink-0">entry</span>
              )}
            </button>
          ) : (
            <>
              <div className="flex items-center gap-1.5 px-1.5 py-0.5" style={{ color: "var(--ink-muted)" }}>
                <span aria-hidden>📁</span>
                <span className="truncate font-mono">{child.name}</span>
              </div>
              <div className="pl-3">
                <SkillFileTree node={child} selectedPath={selectedPath} onSelect={onSelect} />
              </div>
            </>
          )}
        </li>
      ))}
    </ul>
  );
}

function SkillsTab() {
  const { t } = useI18n();
  const [skills, setSkills] = useState<SkillItem[] | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [selectedFile, setSelectedFile] = useState<Record<string, string | null>>({});
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const list = await api.listSkills();
        if (!cancelled) setSkills(Array.isArray(list) ? list : []);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : String(err));
          setSkills([]);
        }
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  if (skills === null) {
    return (
      <div className="text-sm" style={{ color: "var(--ink-muted)" }}>
        {t("common.loading")}
      </div>
    );
  }

  if (error) {
    return (
      <div className="text-sm" style={{ color: "var(--danger)" }}>
        {error}
      </div>
    );
  }

  if (skills.length === 0) {
    return (
      <div className="ovo-panel px-5 py-8 text-center text-sm" style={{ color: "var(--ink-muted)" }}>
        {t("mcp.skillsEmpty")}
      </div>
    );
  }

  return (
    <div className="space-y-2" data-testid="skills-list">
      {skills.map((skill) => (
        <SkillCard
          key={skill.path}
          skill={skill}
          open={Boolean(expanded[skill.name])}
          onToggle={() => setExpanded((current) => ({ ...current, [skill.name]: !expanded[skill.name] }))}
          selectedPath={
            selectedFile[skill.name] ??
            skill.files?.find((file) => file.is_entry)?.path ??
            skill.files?.[0]?.path ??
            null
          }
          onSelectFile={(path) => setSelectedFile((current) => ({ ...current, [skill.name]: path }))}
        />
      ))}
    </div>
  );
}

function SkillCard({
  skill,
  open,
  onToggle,
  selectedPath,
  onSelectFile,
}: {
  skill: SkillItem;
  open: boolean;
  onToggle: () => void;
  selectedPath: string | null;
  onSelectFile: (path: string) => void;
}) {
  const { t } = useI18n();
  const hasTree = Boolean(skill.files && skill.files.length > 1);
  const tree = useMemo(
    () => (hasTree ? buildSkillTree(skill.files ?? []) : null),
    [hasTree, skill.files],
  );
  const activeFile = skill.files?.find((file) => file.path === selectedPath) ?? null;

  return (
    <div data-testid={`skill-${skill.name}`} className="ovo-panel overflow-hidden">
      <button
        type="button"
        data-testid={`skill-expand-${skill.name}`}
        aria-expanded={open}
        onClick={onToggle}
        className="flex w-full items-center gap-2 px-3.5 py-3 text-left"
        style={{ background: "transparent", border: "none", cursor: "pointer" }}
      >
        <IconChevronRight
          size={14}
          style={{
            color: "var(--ink-muted)",
            transform: open ? "rotate(90deg)" : undefined,
            transition: "transform 120ms ease",
          }}
        />
        <span className="text-sm font-medium" style={{ color: "var(--ink-primary)" }}>
          {skill.name}
        </span>
        {skill.read_only && (
          <span className="ovo-badge" data-testid={`skill-readonly-${skill.name}`}>
            {t("mcp.skillReadOnly")}
          </span>
        )}
        <span
          className="ml-auto truncate font-mono text-[11px]"
          style={{ color: "var(--ink-muted)", maxWidth: "40%" }}
        >
          {skill.path}
        </span>
      </button>
      {open && (
        <div className="px-3.5 pb-3.5">
          {skill.description && (
            <p className="mb-2 text-xs" style={{ color: "var(--ink-secondary)" }}>
              {skill.description}
            </p>
          )}
          {hasTree && tree ? (
            <div className="flex flex-col gap-3 md:flex-row" data-testid={`skill-files-${skill.name}`}>
              <nav
                aria-label={t("mcp.skillFiles")}
                className="ovo-inset w-full shrink-0 p-2 md:w-56"
              >
                <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {t("mcp.skillFiles")}
                </div>
                <SkillFileTree node={tree} selectedPath={selectedPath} onSelect={onSelectFile} />
              </nav>
              <div className="min-w-0 flex-1">
                <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                  {selectedPath ?? t("mcp.skillInstructions")}
                </div>
                <div
                  data-testid={`skill-file-viewer-${skill.name}`}
                  className="ovo-inset overflow-x-auto p-3"
                >
                  {activeFile ? (
                    activeFile.relative_path.toLowerCase().endsWith(".md") ? (
                      <div
                        className="ovo-md"
                        dangerouslySetInnerHTML={{ __html: renderMarkdown(activeFile.content) }}
                      />
                    ) : (
                      <pre
                        className="whitespace-pre-wrap break-words text-xs"
                        style={{ color: "var(--code-ink)" }}
                      >
                        {activeFile.content}
                      </pre>
                    )
                  ) : (
                    <span className="text-xs" style={{ color: "var(--ink-muted)" }}>
                      {t("common.loading")}
                    </span>
                  )}
                </div>
              </div>
            </div>
          ) : (
            <>
              <div className="mb-1 text-[11px] font-semibold" style={{ color: "var(--ink-muted)" }}>
                {t("mcp.skillInstructions")}
              </div>
              <div
                data-testid={`skill-instructions-${skill.name}`}
                className="ovo-md"
                dangerouslySetInnerHTML={{ __html: renderMarkdown(skillBody(skill)) }}
              />
            </>
          )}
        </div>
      )}
    </div>
  );
}