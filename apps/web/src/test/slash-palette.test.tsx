import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { installFetchMock, jsonResponse, renderWithProviders, TEST_USER } from "./helpers";

const EMPTY_STREAM = { active: false, text: "" };

const SKILLS = [
  {
    name: "browser",
    path: "skills/browser",
    description: "Drive the browser to open pages and interact.",
    read_only: true,
  },
  {
    name: "desktop",
    path: "skills/desktop",
    description: "Control the local desktop.",
    read_only: true,
  },
  {
    name: "manage-cron",
    path: "skills/manage-cron",
    description: "Create and manage scheduled tasks.",
    read_only: true,
  },
];

function mockApi() {
  return installFetchMock((url) => {
    if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
    if (url.endsWith("/skills")) return jsonResponse(SKILLS);
    return null;
  });
}

function renderChat(overrides: {
  onSend?: (content: string) => Promise<boolean>;
} = {}) {
  const onSend = overrides.onSend ?? vi.fn(async () => true);
  return renderWithProviders(
    <ChatView
      messages={[]}
      streaming={EMPTY_STREAM}
      approval={null}
      onSend={onSend}
      onDecision={() => undefined}
      onSideQuest={vi.fn(async () => true)}
      onNewTopic={vi.fn(async () => true)}
      onRewind={vi.fn(async () => null)}
    />,
  );
}

beforeEach(() => {
  localStorage.clear();
});

it("shows commands and skills in the slash palette, filters, selects, completes, and escapes", async () => {
  mockApi();
  const onSend = vi.fn(async () => true);
  renderChat({ onSend });

  const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;
  expect(composer.getAttribute("placeholder")).toBe("Message OvO, / for commands...");

  fireEvent.change(composer, { target: { value: "/" } });
  const palette = await screen.findByTestId("slash-command-palette");
  await waitFor(() => expect(screen.getByTestId("slash-command-item-browser")).toBeInTheDocument());

  // Two grouped sections: built-in Commands + Skills from api.listSkills().
  expect(palette.textContent).toContain("Commands");
  expect(palette.textContent).toContain("Skills");
  expect(screen.getByTestId("slash-command-item-btw")).toBeInTheDocument();
  expect(screen.getByTestId("slash-command-item-new")).toBeInTheDocument();
  expect(screen.getByTestId("slash-command-item-compact")).toBeInTheDocument();
  expect(screen.getByTestId("slash-command-item-undo")).toBeInTheDocument();
  expect(screen.getByTestId("slash-command-item-browser")).toBeInTheDocument();
  expect(screen.getByTestId("slash-command-item-desktop")).toBeInTheDocument();
  expect(screen.getByTestId("slash-command-item-manage-cron")).toBeInTheDocument();
  expect(screen.getByTestId("slash-command-item-btw")).toHaveAttribute("aria-selected", "true");

  // Live filter across commands + skills: /bro -> browser.
  fireEvent.change(composer, { target: { value: "/bro" } });
  await waitFor(() => expect(screen.getByTestId("slash-command-item-browser")).toBeInTheDocument());
  expect(screen.queryByTestId("slash-command-item-compact")).toBeNull();
  expect(screen.queryByTestId("slash-command-item-desktop")).toBeNull();

  fireEvent.click(screen.getByTestId("slash-command-item-browser"));
  expect(composer).toHaveValue("/browser ");
  expect(document.activeElement).toBe(composer);
  expect(screen.queryByTestId("slash-command-palette")).toBeNull();

  // Alias filtering: /r matches /undo via its `rewind` alias.
  fireEvent.change(composer, { target: { value: "/r" } });
  await waitFor(() => expect(screen.getByTestId("slash-command-item-undo")).toBeInTheDocument());
  expect(screen.getByTestId("slash-command-item-undo")).toHaveAttribute("aria-selected", "true");
  expect(screen.queryByTestId("slash-command-item-compact")).toBeNull();

  // Escape dismisses the palette for the current draft.
  fireEvent.keyDown(composer, { key: "Escape" });
  expect(screen.queryByTestId("slash-command-palette")).toBeNull();

  // Enter on a partial command completes it instead of submitting.
  fireEvent.change(composer, { target: { value: "/c" } });
  await waitFor(() => expect(screen.getByTestId("slash-command-palette")).toBeInTheDocument());
  expect(screen.getByTestId("slash-command-item-compact")).toHaveAttribute(
    "aria-selected",
    "true",
  );
  fireEvent.keyDown(composer, { key: "Enter" });
  expect(onSend).not.toHaveBeenCalled();
  expect(composer).toHaveValue("/compact ");
});

it("navigates seamlessly across command and skill groups with arrows and Tab", async () => {
  mockApi();
  renderChat();

  const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;
  fireEvent.change(composer, { target: { value: "/b" } });
  await waitFor(() => expect(screen.getByTestId("slash-command-item-browser")).toBeInTheDocument());

  expect(screen.getByTestId("slash-command-item-btw")).toHaveAttribute("aria-selected", "true");
  fireEvent.keyDown(composer, { key: "ArrowDown" });
  expect(screen.getByTestId("slash-command-item-browser")).toHaveAttribute(
    "aria-selected",
    "true",
  );
  fireEvent.keyDown(composer, { key: "ArrowUp" });
  expect(screen.getByTestId("slash-command-item-btw")).toHaveAttribute("aria-selected", "true");

  fireEvent.keyDown(composer, { key: "ArrowDown" });
  fireEvent.keyDown(composer, { key: "Tab" });
  expect(composer).toHaveValue("/browser ");
  expect(document.activeElement).toBe(composer);
});

it("uses the localized zh placeholder and slash palette group labels", async () => {
  localStorage.setItem("ovo-locale", "zh");
  mockApi();
  renderChat();

  const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;
  expect(composer.getAttribute("placeholder")).toBe("给 OvO 发消息，输入 / 查看指令与技能…");

  fireEvent.change(composer, { target: { value: "/" } });
  const palette = await screen.findByTestId("slash-command-palette");
  await waitFor(() => expect(screen.getByTestId("slash-command-item-browser")).toBeInTheDocument());
  expect(palette.textContent).toContain("指令");
  expect(palette.textContent).toContain("技能");
});
