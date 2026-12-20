/** Artifacts side panel: kind detection, per-kind preview, one-click download. */

import { fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ArtifactPanel } from "../components/ArtifactPanel";
import { extractArtifacts } from "../lib/artifacts";
import { renderWithProviders } from "./helpers";

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
});

it("extracts fenced artifacts and detects their kinds", () => {
  const content = [
    "Here you go:",
    "```html",
    "<html><body>hi</body></html>",
    "```",
    "and a diagram:",
    "```mermaid",
    "graph TD; A-->B;",
    "```",
    "```python",
    "print('x')",
    "```",
  ].join("\n");

  const artifacts = extractArtifacts(content);
  expect(artifacts).toHaveLength(3);
  expect(artifacts[0].kind).toBe("html");
  expect(artifacts[1].kind).toBe("mermaid");
  expect(artifacts[2].kind).toBe("code");
  expect(artifacts[2].language).toBe("python");
});

it("detects standalone HTML/SVG documents", () => {
  expect(extractArtifacts("<!doctype html><html><body>x</body></html>")[0].kind).toBe("html");
  expect(extractArtifacts("<svg><circle r='4'/></svg>")[0].kind).toBe("svg");
  expect(extractArtifacts("just prose, no fences")).toHaveLength(0);
});

it("renders the correct preview per artifact kind and downloads on click", async () => {
  const createObjectURL = vi.spyOn(URL, "createObjectURL").mockImplementation(() => "blob:ovo-test");
  const revokeObjectURL = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);

  const content = [
    "```html",
    "<html><body><h1>Hello</h1></body></html>",
    "```",
    "```svg",
    "<svg viewBox='0 0 10 10'><circle cx='5' cy='5' r='4' fill='teal'/></svg>",
    "```",
  ].join("\n");

  renderWithProviders(<ArtifactPanel content={content} onClose={() => undefined} />);

  // Two tabs (html, svg).
  expect(screen.getByTestId("artifact-tab-0")).toBeInTheDocument();
  expect(screen.getByTestId("artifact-tab-1")).toBeInTheDocument();

  // Default tab = html -> sandboxed iframe.
  const iframe = screen.getByTestId("artifact-iframe");
  expect(iframe).toBeInTheDocument();
  expect(iframe.getAttribute("sandbox")).toBe("allow-scripts");

  // Switch to svg -> sanitized inline svg surface.
  fireEvent.click(screen.getByTestId("artifact-tab-1"));
  expect(screen.getByTestId("artifact-svg")).toBeInTheDocument();
  expect(screen.queryByTestId("artifact-iframe")).not.toBeInTheDocument();

  // One-click download of the active artifact.
  fireEvent.click(screen.getByTestId("artifact-download"));
  expect(createObjectURL).toHaveBeenCalled();
  expect(revokeObjectURL).toHaveBeenCalled();
});

it("falls back to markdown preview for plain content", () => {
  renderWithProviders(<ArtifactPanel content="# Title\n\nSome **bold** prose." onClose={() => undefined} />);
  expect(screen.getByTestId("artifact-markdown")).toBeInTheDocument();
  expect(screen.queryByTestId("artifact-iframe")).not.toBeInTheDocument();
});