/**
 * Co-Browser header control (desktop only): browser-icon toggle + the
 * human_takeover pill that only appears while the panel is open and a human
 * holds the lock.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CoBrowserControls } from "../components/CoBrowserControls";
import type { CoBrowserStateOut, DesktopApi } from "../lib/desktop";
import { I18nProvider } from "../lib/i18n";

function makeState(overrides: Partial<CoBrowserStateOut> = {}): CoBrowserStateOut {
  return {
    visible: true,
    widthPercent: 40,
    takeover: "cooperative",
    takeoverReason: null,
    takeoverDetail: null,
    agentLabel: null,
    tabs: [],
    ...overrides,
  };
}

function makeApi(state: CoBrowserStateOut): DesktopApi {
  return {
    cobrowserState: vi.fn(async () => state),
    cobrowserSetVisible: vi.fn(async (visible: boolean) => ({ ...state, visible })),
    cobrowserHandBack: vi.fn(async () => ({ ...state, takeover: "cooperative" })),
    cobrowserTakeover: vi.fn(async () => ({ ...state, takeover: "human_takeover" })),
    onCoBrowserStatus: vi.fn(() => () => undefined),
  } as unknown as DesktopApi;
}

function renderControls() {
  return render(
    <I18nProvider>
      <CoBrowserControls />
    </I18nProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  delete window.ovoDesktop;
});

afterEach(() => {
  delete window.ovoDesktop;
  vi.restoreAllMocks();
});

describe("CoBrowserControls", () => {
  it("renders a single browser-icon toggle (no width slider, no idle takeover button)", async () => {
    const api = makeApi(makeState({ visible: false }));
    window.ovoDesktop = api;
    renderControls();

    const toggle = await screen.findByTestId("cobrowser-toggle");
    expect(toggle.getAttribute("aria-label")).toBe("Show co-browser panel");
    expect(toggle.getAttribute("title")).toBe("Show co-browser panel");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(toggle.querySelector("svg")).not.toBeNull();
    expect(toggle.textContent).toBe("");

    expect(screen.queryByTestId("cobrowser-width")).toBeNull();
    expect(screen.queryByTestId("cobrowser-takeover")).toBeNull();
    expect(screen.queryByTestId("cobrowser-human-active")).toBeNull();

    fireEvent.click(toggle);
    await waitFor(() => expect(api.cobrowserSetVisible).toHaveBeenCalledWith(true));
  });

  it("highlights the toggle while the panel is visible and hides it on click", async () => {
    const api = makeApi(makeState({ visible: true }));
    window.ovoDesktop = api;
    renderControls();

    const toggle = await screen.findByTestId("cobrowser-toggle");
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(toggle.getAttribute("aria-label")).toBe("Hide co-browser panel");
    expect((toggle as HTMLElement).style.backgroundColor).toBe("var(--accent-soft)");
    expect((toggle as HTMLElement).style.color).toBe("var(--accent-ink)");

    fireEvent.click(toggle);
    await waitFor(() => expect(api.cobrowserSetVisible).toHaveBeenCalledWith(false));
  });

  it("shows the compact human_takeover pill only while visible + human holds the lock", async () => {
    window.ovoDesktop = makeApi(makeState({ takeover: "human_takeover", visible: false }));
    const hidden = renderControls();
    await waitFor(() => expect(screen.getByTestId("cobrowser-toggle")).toBeInTheDocument());
    expect(screen.queryByTestId("cobrowser-takeover")).toBeNull();
    hidden.unmount();

    const api = makeApi(
      makeState({ takeover: "human_takeover", takeoverReason: "login", visible: true }),
    );
    window.ovoDesktop = api;
    renderControls();

    const pill = await screen.findByTestId("cobrowser-takeover");
    expect(screen.getByTestId("cobrowser-human-active").textContent).toBe("human_takeover_active");
    expect(pill.textContent).toContain("Hand back to OvO");

    fireEvent.click(pill);
    await waitFor(() => expect(api.cobrowserHandBack).toHaveBeenCalledTimes(1));
    expect(api.cobrowserTakeover).not.toHaveBeenCalled();
  });

  it("never offers takeover from the header while the panel is merely cooperative", async () => {
    window.ovoDesktop = makeApi(makeState({ visible: true }));
    renderControls();
    await screen.findByTestId("cobrowser-toggle");
    expect(screen.queryByTestId("cobrowser-takeover")).toBeNull();
  });
});
