/**
 * Co-Browser dock (desktop only): gating, tabs/chrome, navigation, takeover
 * banner + handback, native viewport bounds reporting, and context-to-chat
 * draft insertion.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { CoBrowserDock } from "../components/CoBrowserDock";
import {
  COBROWSER_CONTEXT_EVENT,
  COBROWSER_PENDING_CONTEXT_KEY,
} from "../lib/cobrowserContext";
import type {
  CoBrowserContextPayloadOut,
  CoBrowserStateOut,
  CookieImportProfileInfoOut,
  DesktopApi,
} from "../lib/desktop";
import { I18nProvider } from "../lib/i18n";
import {
  installFetchMock,
  jsonResponse,
  renderWithProviders,
  TEAM_PERSONAL,
  TEST_USER,
} from "./helpers";

function makeState(overrides: Partial<CoBrowserStateOut> = {}): CoBrowserStateOut {
  return {
    visible: true,
    widthPercent: 40,
    takeover: "cooperative",
    takeoverReason: null,
    takeoverDetail: null,
    agentLabel: null,
    tabs: [
      {
        id: "tab-1",
        url: "https://example.com",
        title: "Example",
        active: true,
        loading: false,
        canGoBack: true,
        canGoForward: false,
      },
      {
        id: "tab-2",
        url: "about:blank",
        title: "",
        active: false,
        loading: false,
        canGoBack: false,
        canGoForward: false,
      },
    ],
    ...overrides,
  };
}

function makeImportProfile(
  overrides: Partial<CookieImportProfileInfoOut> = {},
): CookieImportProfileInfoOut {
  return {
    id: "chrome:Default",
    browserId: "chrome",
    browserName: "Google Chrome",
    profileDir: "/tmp/chrome/Default",
    profileName: "Person 1",
    cookieCount: 5,
    domains: [
      { domain: "example.com", count: 3 },
      { domain: "other.org", count: 2 },
    ],
    encryption: { plain: 5, v10: 0, v11: 0, v20: 0 },
    importable: true,
    ...overrides,
  };
}

function makeApi(
  state: CoBrowserStateOut,
  overrides: Partial<DesktopApi> = {},
): DesktopApi & { contextCallback: ((ctx: CoBrowserContextPayloadOut) => void) | null } {
  const api = {
    contextCallback: null as ((ctx: CoBrowserContextPayloadOut) => void) | null,
    getAppInfo: vi.fn(async () => ({ version: "0.1.0", platform: "linux", webDist: "/web" })),
    getDeviceState: vi.fn(async () => ({
      status: "online",
      deviceName: "dev",
      deviceId: "d",
      teamId: "t",
      serverUrl: "http://127.0.0.1:8090",
      paired: true,
    })),
    pairDevice: vi.fn(async () => ({ ok: true })),
    unpairDevice: vi.fn(async () => ({ ok: true })),
    setDeviceServer: vi.fn(async () => ({ ok: true })),
    onDeviceStatus: vi.fn(() => () => undefined),
    freefallDetect: vi.fn(async () => ({
      environment: null,
      mounted: false,
      command: null,
      tools: [],
    })),
    freefallMount: vi.fn(async () => ({
      environment: null,
      mounted: false,
      command: null,
      tools: [],
    })),
    freefallUnmount: vi.fn(async () => ({ ok: true })),
    freefallStatus: vi.fn(async () => ({
      environment: null,
      mounted: false,
      command: null,
      tools: [],
    })),
    cobrowserState: vi.fn(async () => state),
    cobrowserTakeover: vi.fn(async () => ({ ...state, takeover: "human_takeover" as const })),
    cobrowserHandBack: vi.fn(async () => ({ ...state, takeover: "cooperative" as const })),
    cobrowserSetVisible: vi.fn(async () => state),
    cobrowserSetWidth: vi.fn(async () => state),
    cobrowserSetBounds: vi.fn(async () => state),
    cobrowserNavigate: vi.fn(async () => state),
    cobrowserGoBack: vi.fn(async () => state),
    cobrowserGoForward: vi.fn(async () => state),
    cobrowserReload: vi.fn(async () => state),
    cobrowserTabOpen: vi.fn(async () => state),
    cobrowserTabActivate: vi.fn(async () => state),
    cobrowserTabClose: vi.fn(async () => state),
    cobrowserOpenExternal: vi.fn(async () => state),
    cobrowserSendContext: vi.fn(async () => true),
    cobrowserImportDiscover: vi.fn(async () => ({
      profiles: [makeImportProfile()],
      imported: { domains: [], importedAt: "", count: 0 },
    })),
    cobrowserImportCookies: vi.fn(async () => ({
      ok: true,
      imported: 2,
      skipped: 1,
      skippedExpired: 0,
      skippedV20: 1,
      failed: 0,
      importedDomains: ["example.com"],
      warning: "App-Bound Encryption (v20) blocked 1 cookie(s) from being imported.",
    })),
    cobrowserImportClear: vi.fn(async () => ({ ok: true, removed: 2 })),
    onCoBrowserStatus: vi.fn(() => () => undefined),
    onCoBrowserContext: vi.fn((callback: (ctx: CoBrowserContextPayloadOut) => void) => {
      api.contextCallback = callback;
      return () => undefined;
    }),
    ...overrides,
  };
  return api as unknown as DesktopApi & {
    contextCallback: ((ctx: CoBrowserContextPayloadOut) => void) | null;
  };
}

function renderDock() {
  return render(
    <I18nProvider>
      <CoBrowserDock />
    </I18nProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  delete window.ovoDesktop;
});

afterEach(() => {
  delete window.ovoDesktop;
  vi.restoreAllMocks();
});

describe("CoBrowserDock", () => {
  it("renders nothing when window.ovoDesktop is absent (standalone web)", () => {
    const { container } = renderDock();
    expect(container.querySelector('[data-testid="cobrowser-dock"]')).toBeNull();
  });

  it("renders nothing when the co-browser is not visible", async () => {
    const api = makeApi(makeState({ visible: false }));
    window.ovoDesktop = api;
    renderDock();
    await waitFor(() => expect(api.cobrowserState).toHaveBeenCalled());
    expect(screen.queryByTestId("cobrowser-dock")).toBeNull();
  });

  it("renders tabs, URL bar, navigation buttons, and wires actions", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();

    expect(await screen.findByTestId("cobrowser-dock")).toBeInTheDocument();
    expect(screen.getByTestId("cobrowser-tab-tab-1").textContent).toContain("Example");
    expect(screen.getByTestId("cobrowser-tab-tab-2").textContent).toContain("New tab");
    const urlInput = screen.getByTestId("cobrowser-url") as HTMLInputElement;
    expect(urlInput.value).toBe("https://example.com");
    expect(screen.getByTestId("cobrowser-back")).toBeInTheDocument();
    expect(screen.getByTestId("cobrowser-forward")).toBeInTheDocument();
    expect(screen.getByTestId("cobrowser-reload")).toBeInTheDocument();

    fireEvent.change(urlInput, { target: { value: "example.org" } });
    fireEvent.submit(urlInput.closest("form") as HTMLFormElement);
    await waitFor(() => expect(api.cobrowserNavigate).toHaveBeenCalledWith("example.org"));

    fireEvent.click(screen.getByTestId("cobrowser-back"));
    fireEvent.click(screen.getByTestId("cobrowser-forward"));
    fireEvent.click(screen.getByTestId("cobrowser-reload"));
    fireEvent.click(screen.getByTestId("cobrowser-tab-select-tab-2"));
    fireEvent.click(screen.getByTestId("cobrowser-tab-close-tab-1"));
    fireEvent.click(screen.getByTestId("cobrowser-tab-new"));
    fireEvent.click(screen.getByTestId("cobrowser-send-context"));
    fireEvent.click(screen.getByTestId("cobrowser-open-external"));
    fireEvent.click(screen.getByTestId("cobrowser-close"));

    await waitFor(() => {
      expect(api.cobrowserGoBack).toHaveBeenCalled();
      expect(api.cobrowserGoForward).toHaveBeenCalled();
      expect(api.cobrowserReload).toHaveBeenCalled();
      expect(api.cobrowserTabActivate).toHaveBeenCalledWith("tab-2");
      expect(api.cobrowserTabClose).toHaveBeenCalledWith("tab-1");
      expect(api.cobrowserTabOpen).toHaveBeenCalled();
      expect(api.cobrowserSendContext).toHaveBeenCalledWith("page");
      expect(api.cobrowserOpenExternal).toHaveBeenCalled();
      expect(api.cobrowserSetVisible).toHaveBeenCalledWith(false);
    });
  });

  it("shows the amber takeover banner with detail + handback, and the agent pill", async () => {
    const humanState = makeState({
      takeover: "human_takeover",
      takeoverReason: "captcha",
      takeoverDetail: "Complete the CAPTCHA to continue",
    });
    const api = makeApi(humanState);
    window.ovoDesktop = api;
    const { unmount } = renderDock();

    const banner = await screen.findByTestId("cobrowser-takeover-banner");
    expect(banner.textContent).toContain("Complete the CAPTCHA to continue");
    fireEvent.click(screen.getByTestId("cobrowser-handback"));
    await waitFor(() => expect(api.cobrowserHandBack).toHaveBeenCalled());
    unmount();

    const agentApi = makeApi(makeState({ agentLabel: "正在点击「Sign in」" }));
    window.ovoDesktop = agentApi;
    renderDock();
    const agentBanner = await screen.findByTestId("cobrowser-agent-banner");
    expect(agentBanner.textContent).toContain("OvO · 正在点击「Sign in」");
    fireEvent.click(screen.getByTestId("cobrowser-dock-takeover"));
    await waitFor(() => expect(agentApi.cobrowserTakeover).toHaveBeenCalled());
  });

  it("reports viewport bounds on mount and clears them on unmount", async () => {
    const rect = {
      x: 100,
      y: 50,
      left: 100,
      top: 50,
      right: 500,
      bottom: 650,
      width: 400,
      height: 600,
      toJSON: () => ({}),
    } as DOMRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(rect);
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    const { unmount } = renderDock();

    await screen.findByTestId("cobrowser-viewport");
    await waitFor(() =>
      expect(api.cobrowserSetBounds).toHaveBeenCalledWith({
        x: 100,
        y: 50,
        width: 400,
        height: 600,
      }),
    );
    unmount();
    expect(api.cobrowserSetBounds).toHaveBeenCalledWith(null);
  });

  it("inserts selection context into the ChatView composer and focuses it", async () => {
    installFetchMock((url) => {
      if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/devices")) return jsonResponse([]);
      return jsonResponse({});
    });
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderWithProviders(
      <ChatView
        messages={[]}
        streaming={{ active: false, text: "" }}
        approval={null}
        onSend={() => undefined}
        onDecision={() => undefined}
      />,
    );

    // Mirror the Layout hand-off: stash pending context, then dispatch the
    // in-page event consumed by ChatView.
    const payload: CoBrowserContextPayloadOut = {
      kind: "selection",
      url: "https://example.com/article",
      title: "Example Article",
      text: "Selected quote",
    };
    act(() => {
      sessionStorage.setItem(COBROWSER_PENDING_CONTEXT_KEY, JSON.stringify(payload));
      window.dispatchEvent(
        new CustomEvent(COBROWSER_CONTEXT_EVENT, { detail: payload }),
      );
    });

    const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;
    await waitFor(() => {
      expect(composer.value).toContain("> Selected quote");
      expect(composer.value).toContain(
        "[Co-Browser: Example Article](https://example.com/article)",
      );
    });
    expect(document.activeElement).toBe(composer);
  });

  it("populates the ChatView composer from pending sessionStorage context", async () => {
    installFetchMock((url) => {
      if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/devices")) return jsonResponse([]);
      return jsonResponse({});
    });
    sessionStorage.setItem(
      COBROWSER_PENDING_CONTEXT_KEY,
      JSON.stringify({
        kind: "page",
        url: "https://example.com/page",
        title: "Page Title",
        text: "Page body text",
      }),
    );
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderWithProviders(
      <ChatView
        messages={[]}
        streaming={{ active: false, text: "" }}
        approval={null}
        onSend={() => undefined}
        onDecision={() => undefined}
      />,
    );

    const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;
    await waitFor(() => {
      expect(composer.value).toContain("[Co-Browser: Page Title](https://example.com/page)");
      expect(composer.value).toContain("> Page body text");
    });
    expect(sessionStorage.getItem(COBROWSER_PENDING_CONTEXT_KEY)).toBeNull();
  });

  it("opens the cookie import modal and renders profiles, domains, counts, and warnings", async () => {
    const api = makeApi(makeState(), {
      cobrowserImportDiscover: vi.fn(async () => ({
        profiles: [
          makeImportProfile({
            warning:
              "Chrome/Edge 140+ App-Bound Encryption (v20) protects 1 cookie(s); these will be skipped.",
          }),
        ],
        imported: { domains: [], importedAt: "", count: 0 },
      })),
    });
    window.ovoDesktop = api;
    renderDock();

    fireEvent.click(await screen.findByTestId("cobrowser-import-open"));
    expect(await screen.findByTestId("cobrowser-import-modal")).toBeInTheDocument();
    await waitFor(() => expect(api.cobrowserImportDiscover).toHaveBeenCalledTimes(1));

    const select = screen.getByTestId("cobrowser-import-profile") as HTMLSelectElement;
    expect(select.value).toBe("chrome:Default");
    expect(select.textContent).toContain("Google Chrome");
    expect(select.textContent).toContain("Person 1");
    expect(select.textContent).toContain("5");

    expect(screen.getByTestId("cobrowser-import-domain-example.com").textContent).toContain(
      "example.com",
    );
    expect(screen.getByTestId("cobrowser-import-domain-example.com").textContent).toContain("3");
    expect(screen.getByTestId("cobrowser-import-domain-other.org").textContent).toContain("2");
    expect(screen.getByTestId("cobrowser-import-warning").textContent).toContain("v20");
    expect(screen.getByTestId("cobrowser-import-consent")).not.toBeChecked();
  });

  it("filters domains and supports select-all / clear selection", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();

    fireEvent.click(await screen.findByTestId("cobrowser-import-open"));
    await screen.findByTestId("cobrowser-import-modal");
    await waitFor(() => expect(api.cobrowserImportDiscover).toHaveBeenCalled());

    const search = screen.getByTestId("cobrowser-import-search") as HTMLInputElement;
    fireEvent.change(search, { target: { value: "other" } });
    expect(screen.queryByTestId("cobrowser-import-domain-example.com")).toBeNull();
    expect(screen.getByTestId("cobrowser-import-domain-other.org")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("cobrowser-import-select-all"));
    expect(
      (
        screen
          .getByTestId("cobrowser-import-domain-other.org")
          .querySelector('input[type="checkbox"]') as HTMLInputElement
      ).checked,
    ).toBe(true);
    expect(screen.getByTestId("cobrowser-import-selected-count").textContent).toContain("1 / 2");

    fireEvent.click(screen.getByTestId("cobrowser-import-clear-selection"));
    expect(screen.getByTestId("cobrowser-import-selected-count").textContent).toContain("0 / 2");
  });

  it("gates import submit on explicit consent AND at least one selected domain", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();

    fireEvent.click(await screen.findByTestId("cobrowser-import-open"));
    await screen.findByTestId("cobrowser-import-modal");
    await waitFor(() => expect(api.cobrowserImportDiscover).toHaveBeenCalled());

    const submit = screen.getByTestId("cobrowser-import-submit") as HTMLButtonElement;
    expect(submit.disabled).toBe(true);

    const domainCheckbox = screen
      .getByTestId("cobrowser-import-domain-example.com")
      .querySelector('input[type="checkbox"]') as HTMLInputElement;
    fireEvent.click(domainCheckbox);
    expect(submit.disabled).toBe(true);

    fireEvent.click(screen.getByTestId("cobrowser-import-consent"));
    expect(submit.disabled).toBe(false);

    fireEvent.click(domainCheckbox);
    expect(submit.disabled).toBe(true);

    fireEvent.click(domainCheckbox);
    fireEvent.click(screen.getByTestId("cobrowser-import-consent"));
    expect(submit.disabled).toBe(true);

    expect(api.cobrowserImportCookies).not.toHaveBeenCalled();
  });

  it("imports selected domains and renders the result summary + imported domains", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();

    fireEvent.click(await screen.findByTestId("cobrowser-import-open"));
    await screen.findByTestId("cobrowser-import-modal");
    await waitFor(() => expect(api.cobrowserImportDiscover).toHaveBeenCalled());

    fireEvent.click(
      screen
        .getByTestId("cobrowser-import-domain-example.com")
        .querySelector('input[type="checkbox"]') as HTMLInputElement,
    );
    fireEvent.click(screen.getByTestId("cobrowser-import-consent"));
    fireEvent.click(screen.getByTestId("cobrowser-import-submit"));

    await waitFor(() =>
      expect(api.cobrowserImportCookies).toHaveBeenCalledWith({
        profileId: "chrome:Default",
        domains: ["example.com"],
        consent: true,
      }),
    );

    const result = await screen.findByTestId("cobrowser-import-result");
    expect(result.textContent).toContain("Imported 2");
    expect(result.textContent).toContain("skipped 1");
    expect(result.textContent).toContain("v20 1");
    expect(result.textContent).toContain("failed 0");
    expect(screen.getByTestId("cobrowser-import-result-warning").textContent).toContain("v20");
    expect(screen.getByTestId("cobrowser-imported-domains").textContent).toContain(
      "example.com",
    );
  });

  it("clears imported cookies (and all cookies) from the modal", async () => {
    const api = makeApi(makeState(), {
      cobrowserImportDiscover: vi.fn(async () => ({
        profiles: [makeImportProfile()],
        imported: {
          domains: ["example.com"],
          importedAt: "2026-01-01T00:00:00.000Z",
          count: 2,
        },
      })),
    });
    window.ovoDesktop = api;
    renderDock();

    fireEvent.click(await screen.findByTestId("cobrowser-import-open"));
    await screen.findByTestId("cobrowser-import-modal");
    await waitFor(() => expect(api.cobrowserImportDiscover).toHaveBeenCalled());
    expect(screen.getByTestId("cobrowser-imported-domains").textContent).toContain(
      "example.com",
    );

    fireEvent.click(screen.getByTestId("cobrowser-import-clear-imported"));
    await waitFor(() =>
      expect(api.cobrowserImportClear).toHaveBeenCalledWith("imported"),
    );
    expect(await screen.findByTestId("cobrowser-import-clear-result")).toBeInTheDocument();
    expect(screen.getByTestId("cobrowser-imported-domains").textContent).not.toContain(
      "example.com",
    );

    fireEvent.click(screen.getByTestId("cobrowser-import-clear-all"));
    await waitFor(() => expect(api.cobrowserImportClear).toHaveBeenCalledWith("all"));
  });
});
