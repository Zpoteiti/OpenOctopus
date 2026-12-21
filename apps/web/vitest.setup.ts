import "@testing-library/jest-dom/vitest";

// jsdom lacks these browser APIs the UI relies on; minimal stubs keep tests
// focused on behaviour, not polyfill noise.
if (typeof window !== "undefined" && !window.matchMedia) {
  window.matchMedia = (query: string) =>
    ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }) as unknown as MediaQueryList;
}

if (!URL.createObjectURL) {
  URL.createObjectURL = () => "blob:ovo-test";
  URL.revokeObjectURL = () => undefined;
}

// mermaid touches ResizeObserver in some environments.
if (typeof window !== "undefined" && !window.ResizeObserver) {
  window.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
}