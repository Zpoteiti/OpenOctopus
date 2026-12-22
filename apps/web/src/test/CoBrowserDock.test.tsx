/**
 * Co-Browser dock (desktop only): gating, tabs/compact chrome toolbar,
 * navigation, takeover banner + handback, native viewport bounds reporting,
 * context-to-chat draft insertion, the native element picker toggle, and the
 * picked-element comment bar.
 */

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ChatView } from "../components/ChatView";
import { CoBrowserDock } from "../components/CoBrowserDock";
import {
  COBROWSER_CONTEXT_EVENT,
  COBROWSER_PENDING_CONTEXT_KEY,
  buildCoBrowserElementContext,
  formatCoBrowserContext,
} from "../lib/cobrowserContext";
import type {
  CoBrowserContextPayloadOut,
  CoBrowserPickedElementOut,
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

type PickedCallback = (element: CoBrowserPickedElementOut) => void;

function makeApi(
  state: CoBrowserStateOut,
  overrides: Partial<DesktopApi> = {},
): DesktopApi & {
  contextCallback: ((ctx: CoBrowserContextPayloadOut) => void) | null;
  pickedCallback: PickedCallback | null;
} {
  const api = {
    contextCallback: null as ((ctx: CoBrowserContextPayloadOut) => void) | null,
    pickedCallback: null as PickedCallback | null,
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
    cobrowserInspectStart: vi.fn(async () => ({ ...state, inspectActive: true })),
    cobrowserInspectCancel: vi.fn(async () => ({ ...state, inspectActive: false })),
    cobrowserInspectClear: vi.fn(async () => ({ ok: true })),
    onCoBrowserElementPicked: vi.fn((callback: PickedCallback) => {
      api.pickedCallback = callback;
      return () => undefined;
    }),
    ...overrides,
  };
  return api as unknown as DesktopApi & {
    contextCallback: ((ctx: CoBrowserContextPayloadOut) => void) | null;
    pickedCallback: PickedCallback | null;
  };
}

function makePickedElement(
  overrides: Partial<CoBrowserPickedElementOut> = {},
): CoBrowserPickedElementOut {
  return {
    tabId: "tab-1",
    eref: "@e1",
    backendNodeId: 4242,
    selector: "button#signin.btn-primary",
    tagName: "button",
    label: "button · Sign in",
    role: "button",
    name: "Sign in",
    textSnippet: "Sign in to your account",
    url: "https://example.com/login",
    title: "Example",
    rect: { x: 100, y: 200, width: 240, height: 48 },
    ...overrides,
  };
}

function renderDock() {
  return render(
    <MemoryRouter initialEntries={["/chat"]}>
      <I18nProvider>
        <CoBrowserDock />
      </I18nProvider>
    </MemoryRouter>,
  );
}

/**
 * The dock body mounts from an async state update; wait until its effects
 * (including the element-picker subscription) have actually run.
 */
async function waitForDock(api: ReturnType<typeof makeApi>): Promise<void> {
  await screen.findByTestId("cobrowser-dock");
  await waitFor(() => expect(api.onCoBrowserElementPicked).toHaveBeenCalled());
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

  // -- compact icon toolbar ------------------------------------------------------

  it("renders the compact icon toolbar: close + inspect are fixed-size and never clipped", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();

    const toolbar = await screen.findByTestId("cobrowser-toolbar");
    expect(toolbar.className).toContain("overflow-hidden");

    const toolbarIds = [
      "cobrowser-back",
      "cobrowser-forward",
      "cobrowser-reload",
      "cobrowser-url",
      "cobrowser-inspect",
      "cobrowser-close",
    ];
    for (const testId of toolbarIds) {
      expect(within(toolbar).getByTestId(testId)).toBeInTheDocument();
    }
    for (const testId of [
      "cobrowser-send-context",
      "cobrowser-import-open",
      "cobrowser-open-external",
    ]) {
      expect(screen.getByTestId(testId)).toBeInTheDocument();
    }

    const closeButton = screen.getByTestId("cobrowser-close");
    expect(closeButton.className).toContain("shrink-0");
    expect(closeButton.getAttribute("aria-label")).toBe("Close co-browser");
    expect(closeButton.getAttribute("title")).toBe("Close co-browser");
    expect(closeButton.querySelector("svg")).not.toBeNull();

    // Every toolbar control is an accessible icon button (no text labels).
    for (const testId of toolbarIds.filter((id) => id !== "cobrowser-url")) {
      const button = screen.getByTestId(testId);
      expect(button.getAttribute("aria-label")).toBeTruthy();
      expect(button.getAttribute("title")).toBe(button.getAttribute("aria-label"));
      expect(button.querySelector("svg")).not.toBeNull();
      expect(button.textContent).toBe("");
    }

    const urlForm = (screen.getByTestId("cobrowser-url") as HTMLInputElement).closest("form");
    expect(urlForm?.className).toContain("min-w-0");
    expect(urlForm?.className).toContain("flex-1");

    // The inspect button starts disarmed and no comment bar is shown.
    expect(screen.getByTestId("cobrowser-inspect").getAttribute("aria-pressed")).toBe("false");
    expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull();
  });

  it("toggles the native element picker: start when disarmed, cancel when armed", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();

    const inspectButton = await screen.findByTestId("cobrowser-inspect");
    expect(inspectButton.getAttribute("aria-label")).toBe("Pick an element on the page");

    fireEvent.click(inspectButton);
    await waitFor(() => expect(api.cobrowserInspectStart).toHaveBeenCalledTimes(1));
    expect(api.cobrowserInspectCancel).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.getByTestId("cobrowser-inspect").getAttribute("aria-pressed")).toBe("true"),
    );
    expect(screen.getByTestId("cobrowser-inspect").getAttribute("aria-label")).toBe(
      "Cancel element picking",
    );

    fireEvent.click(screen.getByTestId("cobrowser-inspect"));
    await waitFor(() => expect(api.cobrowserInspectCancel).toHaveBeenCalledTimes(1));
    expect(api.cobrowserInspectStart).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.getByTestId("cobrowser-inspect").getAttribute("aria-pressed")).toBe("false"),
    );
  });

  it("renders the inspect button as armed when the main process reports inspectActive", async () => {
    const api = makeApi(makeState({ inspectActive: true }));
    window.ovoDesktop = api;
    renderDock();
    await waitFor(() =>
      expect(screen.getByTestId("cobrowser-inspect").getAttribute("aria-pressed")).toBe("true"),
    );
  });

  // -- picked-element comment bar ------------------------------------------------

  it("shows the comment bar for a picked element and submitting sends the formatted context", async () => {
    installFetchMock((url) => {
      if (url.endsWith("/auth/me")) return jsonResponse(TEST_USER);
      if (url.endsWith("/teams")) return jsonResponse([TEAM_PERSONAL]);
      if (url.endsWith("/devices")) return jsonResponse([]);
      return jsonResponse({});
    });
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderWithProviders(
      <MemoryRouter initialEntries={["/chat"]}>
        <ChatView
          messages={[]}
          streaming={{ active: false, text: "" }}
          approval={null}
          onSend={() => undefined}
          onDecision={() => undefined}
        />
        <CoBrowserDock />
      </MemoryRouter>,
    );
    await waitForDock(api);
    expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull();

    act(() => {
      api.pickedCallback?.(makePickedElement());
    });

    const bar = await screen.findByTestId("cobrowser-comment-bar");
    expect(screen.getByTestId("cobrowser-comment-ref").textContent).toBe("@e1");
    expect(screen.getByTestId("cobrowser-comment-selector").textContent).toBe(
      "button#signin.btn-primary",
    );

    const input = screen.getByTestId("cobrowser-comment-input") as HTMLInputElement;
    expect(input.getAttribute("placeholder")).toBe("Add an optional comment...");
    expect(document.activeElement).toBe(input);

    fireEvent.change(input, { target: { value: "Please sign in here" } });
    fireEvent.submit(bar);

    // The comment bar closes and the native highlight is cleared.
    await waitFor(() => expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull());
    expect(api.cobrowserInspectClear).toHaveBeenCalledTimes(1);

    // The formatted element context lands in the chat composer.
    const composer = screen.getByTestId("chat-composer") as HTMLTextAreaElement;
    await waitFor(() => {
      expect(composer.value).toContain(
        "[Co-Browser Element @e1: `button#signin.btn-primary` on Example](https://example.com/login)",
      );
      expect(composer.value).toContain("> Sign in to your account");
      expect(composer.value).toContain("Comment: Please sign in here");
    });
  });

  it("sends a picked element without a comment via the Send button (no Comment line)", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();
    await waitForDock(api);

    const received: CoBrowserContextPayloadOut[] = [];
    const onContext = (event: Event) => {
      received.push((event as CustomEvent<CoBrowserContextPayloadOut>).detail);
    };
    window.addEventListener(COBROWSER_CONTEXT_EVENT, onContext);
    try {
      act(() => {
        api.pickedCallback?.(makePickedElement({ textSnippet: null }));
      });
      fireEvent.click(await screen.findByTestId("cobrowser-comment-send"));
      await waitFor(() => expect(received).toHaveLength(1));
    } finally {
      window.removeEventListener(COBROWSER_CONTEXT_EVENT, onContext);
    }

    expect(received[0]).toMatchObject({
      kind: "selection",
      eref: "@e1",
      selector: "button#signin.btn-primary",
      comment: "",
      text: "",
    });
    expect(formatCoBrowserContext(received[0] as CoBrowserContextPayloadOut)).toBe(
      "[Co-Browser Element @e1: `button#signin.btn-primary` on Example](https://example.com/login)\n",
    );
    await waitFor(() => expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull());
    expect(api.cobrowserInspectClear).toHaveBeenCalledTimes(1);
  });

  it("Escape cancels the picked element: clears the highlight and sends nothing", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();
    await waitForDock(api);

    const received: CoBrowserContextPayloadOut[] = [];
    const onContext = (event: Event) => {
      received.push((event as CustomEvent<CoBrowserContextPayloadOut>).detail);
    };
    window.addEventListener(COBROWSER_CONTEXT_EVENT, onContext);
    try {
      act(() => {
        api.pickedCallback?.(makePickedElement());
      });
      const input = await screen.findByTestId("cobrowser-comment-input");
      fireEvent.change(input, { target: { value: "draft note" } });
      fireEvent.keyDown(input, { key: "Escape" });
      await waitFor(() => expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull());
    } finally {
      window.removeEventListener(COBROWSER_CONTEXT_EVENT, onContext);
    }

    expect(api.cobrowserInspectClear).toHaveBeenCalledTimes(1);
    expect(received).toHaveLength(0);
    expect(sessionStorage.getItem(COBROWSER_PENDING_CONTEXT_KEY)).toBeNull();
  });

  it("the × button cancels the picked element as well", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();
    await waitForDock(api);

    act(() => {
      api.pickedCallback?.(makePickedElement());
    });
    fireEvent.click(await screen.findByTestId("cobrowser-comment-cancel"));

    await waitFor(() => expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull());
    expect(api.cobrowserInspectClear).toHaveBeenCalledTimes(1);
  });

  it("closes the comment bar when the active tab changes", async () => {
    const api = makeApi(makeState());
    window.ovoDesktop = api;
    renderDock();
    await waitForDock(api);

    act(() => {
      api.pickedCallback?.(makePickedElement());
    });
    await screen.findByTestId("cobrowser-comment-bar");

    act(() => {
      vi.mocked(api.cobrowserTabActivate).mockResolvedValue({
        ...makeState(),
        tabs: [
          { ...makeState().tabs[0], active: false },
          { ...makeState().tabs[1], active: true },
        ],
      } as CoBrowserStateOut);
    });
    fireEvent.click(screen.getByTestId("cobrowser-tab-select-tab-2"));
    await waitFor(() => expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull());
  });

  // -- formatter + empty state ---------------------------------------------------

  it("formats element context cleanly (empty snippet/comment omitted, markdown-breaking brackets removed)", () => {
    const picked = makePickedElement({ selector: "a[x]", title: "Evil] title" });
    const payload = buildCoBrowserElementContext(picked, "  check this  ");
    expect(payload.comment).toBe("check this");
    expect(payload.kind).toBe("selection");
    expect(formatCoBrowserContext(payload)).toBe(
      "[Co-Browser Element @e1: `ax` on Evil title](https://example.com/login)\n" +
        "> Sign in to your account\n" +
        "Comment: check this\n",
    );

    const bare: CoBrowserContextPayloadOut = {
      kind: "element",
      url: "https://example.com",
      title: "Example",
      text: "",
      eref: "@e2",
      selector: "#id",
    };
    expect(formatCoBrowserContext(bare)).toBe(
      "[Co-Browser Element @e2: `#id` on Example](https://example.com)\n",
    );

    // Plain page / selection payloads keep their original layout.
    expect(
      formatCoBrowserContext({ kind: "page", url: "https://e.com", title: "T", text: "body" }),
    ).toBe("[Co-Browser: T](https://e.com)\n> body\n\n");
  });

  it("shows subtle idle text instead of an endless loading state when no tab is open", async () => {
    const api = makeApi(makeState({ tabs: [] }));
    window.ovoDesktop = api;
    renderDock();

    const idle = await screen.findByTestId("cobrowser-idle");
    expect(idle.textContent).toBe("No open tab");
    expect(screen.queryByTestId("cobrowser-loading")).toBeNull();
    expect(screen.queryByTestId("cobrowser-comment-bar")).toBeNull();
  });

  it("shows the loading state while the active tab is loading", async () => {
    const api = makeApi(
      makeState({
        tabs: [
          {
            id: "tab-1",
            url: "https://example.com",
            title: "Example",
            active: true,
            loading: true,
            canGoBack: false,
            canGoForward: false,
          },
        ],
      }),
    );
    window.ovoDesktop = api;
    renderDock();
    expect((await screen.findByTestId("cobrowser-loading")).textContent).toBe("Loading…");
    expect(screen.queryByTestId("cobrowser-idle")).toBeNull();
  });
});
