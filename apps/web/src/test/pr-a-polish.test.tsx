import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { MessageBubble } from "../components/MessageBubble";
import { I18nProvider } from "../lib/i18n";
import { WorkspacePage } from "../pages/WorkspacePage";
import { AuthProvider } from "../state/auth";
import { TeamsProvider } from "../state/teams";

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

function jsonResp(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("PR A polish regressions", () => {
  it("renders interleaved timeline and collapses resolved approval messages", () => {
    const { container } = render(
      <I18nProvider>
        <MessageBubble
          message={{
            id: "m-tl",
            session_id: "s1",
            author_id: null,
            role: "assistant",
            kind: "message",
            content: "Final reply",
            tool_name: null,
            tool_call_id: null,
            created_at: "2026-12-22T00:00:00Z",
            detail: {
              timeline: [
                { kind: "reasoning", text: "First thought" },
                { kind: "text", text: "Intermediate update" },
                {
                  kind: "tool_call",
                  id: "tc1",
                  name: "ls",
                  args: { path: "/cloud" },
                  result: "[]",
                  status: "done",
                },
                { kind: "text", text: "Final reply" },
              ],
            },
          }}
        />
        <MessageBubble
          message={{
            id: "m-ap",
            session_id: "s1",
            author_id: null,
            role: "assistant",
            kind: "approval_request",
            content: "Approval required",
            tool_name: null,
            tool_call_id: null,
            created_at: "2026-12-22T00:00:01Z",
            detail: {
              status: "approve",
              actions: [{ name: "write_file", args: { file_path: "/cloud/intro.md" } }],
            },
          }}
        />
      </I18nProvider>,
    );

    expect(screen.getByTestId("timeline-saved").textContent).toContain("Intermediate update");
    expect(screen.getByTestId("timeline-saved").textContent).toContain("Final reply");
    expect(screen.getByTestId("bubble-m-ap").querySelector("details")).not.toBeNull();
    expect(screen.getByTestId("bubble-m-ap").textContent).toContain("write_file");
    expect(container.textContent).toContain("/cloud/intro.md");
  });

  it("suppresses duplicate pending approval bubble when active approval card is shown", () => {
    render(
      <I18nProvider>
        <AuthProvider>
          <ChatView
            messages={[
              {
                id: "m-pending",
                role: "assistant",
                kind: "approval_request",
                content: "Approval required",
                detail: { actions: [{ name: "execute", args: { command: "ls" } }] },
              },
              {
                id: "m-queued",
                role: "user",
                kind: "message",
                content: "Follow-up waiting in queue",
                detail: { delivery: "queued", status: "queued" },
              },
            ]}
            streaming={{ active: false, text: "" }}
            approval={{
              session_id: "s1",
              pending: true,
              actions: [{ name: "execute", args: { command: "ls" } }],
              allowed_decisions: ["approve", "reject"],
            }}
            onSend={vi.fn()}
            onDecision={vi.fn()}
          />
        </AuthProvider>
      </I18nProvider>,
    );

    expect(screen.queryByTestId("bubble-m-pending")).not.toBeInTheDocument();
    expect(screen.queryByTestId("bubble-m-queued")).not.toBeInTheDocument();
    expect(screen.getByTestId("approval-card")).toBeInTheDocument();
  });

  it("aggregates custom connections sharing the same provider label in ModelPicker", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v2/models/available")) {
        return jsonResp({
          org: [],
          personal: [
            {
              id: "c1",
              owner_type: "user",
              owner_id: "u1",
              name: "DTMaaS",
              provider: "openai_compatible",
              api_key_set: true,
              api_key_masked: "••••1111",
              base_url: "https://dt.example/v1",
              default_model: "glm-5.3-flash",
              default_variant: null,
              allowed_models: null,
              is_default: true,
              enabled: true,
              created_at: "2026-12-22T00:00:00Z",
              updated_at: "2026-12-22T00:00:00Z",
              owner_name: "Personal",
            },
            {
              id: "c2",
              owner_type: "user",
              owner_id: "u1",
              name: "DTMaaS",
              provider: "openai_compatible",
              api_key_set: true,
              api_key_masked: "••••2222",
              base_url: "https://dt.example/v1",
              default_model: "deepseek-v4.1-flash",
              default_variant: null,
              allowed_models: null,
              is_default: false,
              enabled: true,
              created_at: "2026-12-22T00:00:00Z",
              updated_at: "2026-12-22T00:00:00Z",
              owner_name: "Personal",
            },
          ],
        });
      }
      if (url.endsWith("/api/v2/models/catalog")) {
        return jsonResp({ providers: [] });
      }
      if (url.endsWith("/api/v2/auth/me")) {
        return jsonResp({
          id: "u1",
          email: "u@example.com",
          display_name: "User",
          is_platform_admin: false,
        });
      }
      return jsonResp({});
    });

    render(
      <I18nProvider>
        <AuthProvider>
          <ChatView
            teamId="t1"
            sessionId="s1"
            isPersonalTeam
            messages={[]}
            streaming={{ active: false, text: "" }}
            approval={null}
            onSend={vi.fn()}
            onDecision={vi.fn()}
          />
        </AuthProvider>
      </I18nProvider>,
    );

    const trigger = await screen.findByTestId("chat-model");
    fireEvent.click(trigger);
    const popover = await screen.findByTestId("chat-model-popover");
    const sections = popover.querySelectorAll("section");
    expect(sections).toHaveLength(1);
    expect(sections[0].textContent).toContain("DTMaaS");
    expect(sections[0].textContent).toContain("2");
  });

  it("WorkspacePage delete button stops propagation and does not open the deleted file", async () => {
    const requestedUrls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      requestedUrls.push(`${init?.method ?? "GET"} ${url}`);
      if (url.endsWith("/api/v2/auth/me")) {
        return jsonResp({
          id: "u1",
          email: "u@example.com",
          display_name: "User",
          is_platform_admin: false,
        });
      }
      if (url.endsWith("/api/v2/teams")) {
        return jsonResp([
          { id: "t1", name: "Personal", slug: "personal", is_personal: true, created_at: "2026-12-22T00:00:00Z" },
        ]);
      }
      if (url.includes("/workspaces/ws1/files/preview")) {
        return jsonResp({ detail: "file not found" }, 404);
      }
      if (url.includes("/workspaces/ws1/files") && (init?.method ?? "GET") === "DELETE") {
        return new Response(null, { status: 204 });
      }
      if (url.includes("/workspaces/ws1/files")) {
        return jsonResp([
          {
            path: "note.md",
            is_dir: false,
            size: 120,
            modified_at: "2026-12-22T00:00:00Z",
          },
        ]);
      }
      if (url.includes("/workspaces")) {
        return jsonResp([
          {
            id: "ws1",
            owner_type: "user",
            owner_id: "u1",
            owner_name: "User",
            team_id: "t1",
            name: "cloud",
            effective_role: "owner",
            is_default: true,
            created_at: "2026-12-22T00:00:00Z",
          },
        ]);
      }
      if (url.endsWith("/devices")) {
        return jsonResp([]);
      }
      return jsonResp({});
    });

    localStorage.setItem("ovo-token", "tok");
    render(
      <I18nProvider>
        <AuthProvider>
          <TeamsProvider>
            <WorkspacePage />
          </TeamsProvider>
        </AuthProvider>
      </I18nProvider>,
    );

    const deleteBtn = await screen.findByTestId("workspace-delete-note.md");
    fireEvent.click(deleteBtn);
    await waitFor(() =>
      expect(requestedUrls.some((u) => u.startsWith("DELETE ") && u.includes("/workspaces/ws1/files"))).toBe(true),
    );
    expect(requestedUrls.some((u) => u.includes("/workspaces/ws1/files/preview"))).toBe(false);
  });
});
