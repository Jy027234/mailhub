import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { WorkspaceAppearanceProvider, WorkspaceAppearanceSettings } from "./workspace-appearance.js";

const STORAGE_KEY = "mailhub.workspace.appearance.v1";

function renderAppearance() {
  return render(
    <WorkspaceAppearanceProvider>
      <main data-testid="workspace-root">
        <WorkspaceAppearanceSettings />
      </main>
    </WorkspaceAppearanceProvider>,
  );
}

function getAccent(): string {
  return getComputedStyle(screen.getByTestId("workspace-root").parentElement!).getPropertyValue("--mh-accent").trim();
}

function getVariable(name: string): string {
  return getComputedStyle(screen.getByTestId("workspace-root").parentElement!).getPropertyValue(name).trim();
}

function parseRgb(hex: string) {
  return {
    r: Number.parseInt(hex.slice(1, 3), 16),
    g: Number.parseInt(hex.slice(3, 5), 16),
    b: Number.parseInt(hex.slice(5, 7), 16),
  };
}

function luminance(hex: string) {
  const rgb = parseRgb(hex);
  const linear = (channel: number) => {
    const value = channel / 255;
    return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * linear(rgb.r) + 0.7152 * linear(rgb.g) + 0.0722 * linear(rgb.b);
}

function contrast(first: string, second: string) {
  const values = [luminance(first), luminance(second)].sort((a, b) => b - a);
  return (values[0] + 0.05) / (values[1] + 0.05);
}

beforeEach(() => {
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.localStorage.clear();
});

describe("workspace appearance", () => {
  it("applies a preset and a valid custom color to the workspace immediately", () => {
    renderAppearance();

    fireEvent.click(screen.getByRole("button", { name: "海湾蓝 #245ad5" }));
    expect(getAccent()).toBe("#245ad5");
    expect(screen.getByRole("button", { name: "海湾蓝 #245ad5" }).getAttribute("aria-pressed")).toBe("true");

    fireEvent.change(screen.getByRole("textbox", { name: "十六进制颜色值" }), { target: { value: "#f4c542" } });
    expect(getAccent()).toBe("#f4c542");
    expect(window.localStorage.getItem(STORAGE_KEY)).toBe("#f4c542");
  });

  it("switches backgrounds, text, borders and controls together and restores the default blue", () => {
    renderAppearance();
    const palette = () => ["ink","muted","surface","canvas","divider","soft","soft-strong","border","accent","accent-text"].map(k => getVariable("--mh-"+k));
    const original = palette();
    expect(screen.getAllByRole("button", {name: /#[a-f0-9]{6}$/})).toHaveLength(9);
    fireEvent.click(screen.getByRole("button", { name: "桑葚红 #99385f" }));
    expect(palette().every((value,i)=>value && value !== original[i])).toBe(true);
    fireEvent.click(screen.getByRole("button",{name:"恢复默认"}));
    expect(palette()).toEqual(original);
  });

  it("restores the saved preference after remounting", () => {
    window.localStorage.setItem(STORAGE_KEY, "#7452a3");
    const firstRender = renderAppearance();
    expect(getAccent()).toBe("#7452a3");

    firstRender.unmount();
    renderAppearance();
    expect(getAccent()).toBe("#7452a3");
    expect((screen.getByRole("textbox", { name: "十六进制颜色值" }) as HTMLInputElement).value).toBe("#7452a3");
  });

  it("ignores invalid stored values and does not apply invalid hex input", () => {
    window.localStorage.setItem(STORAGE_KEY, "green");
    renderAppearance();
    expect(getAccent()).toBe("#1b50ed");

    const input = screen.getByRole("textbox", { name: "十六进制颜色值" });
    fireEvent.change(input, { target: { value: "#12ab" } });
    expect(getAccent()).toBe("#1b50ed");
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(window.localStorage.getItem(STORAGE_KEY)).toBe("green");
  });

  it("applies the choice for this session and explains when storage is unavailable", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    renderAppearance();

    fireEvent.click(screen.getByRole("button", { name: "鸢尾紫 #7452a3" }));
    expect(getAccent()).toBe("#7452a3");
    expect(screen.getByRole("status").textContent).toContain("刷新后可能无法保留");
  });

  it("chooses button text with readable contrast and derives accessible accent text", () => {
    const scenarios = ["#2d6a4f", "#245ad5", "#7452a3", "#475569", "#f4c542", "#808080", "#ffffff", "#000000"];
    renderAppearance();
    const input = screen.getByRole("textbox", { name: "十六进制颜色值" });

    for (const color of scenarios) {
      fireEvent.change(input, { target: { value: color } });
      const foreground = getVariable("--mh-accent-foreground");
      expect(["#ffffff", "#000000"]).toContain(foreground);
      expect(contrast(color, foreground)).toBeGreaterThanOrEqual(4.5);
      expect(contrast(getVariable("--mh-accent-hover"), foreground)).toBeGreaterThanOrEqual(4.5);
      expect(contrast(getVariable("--mh-accent-text"), "#ffffff")).toBeGreaterThanOrEqual(4.5);
      for (const surface of ["--mh-surface","--mh-soft","--mh-soft-strong"]) {
        for (const ink of ["--mh-accent-text","--mh-ink","--mh-muted"]) {
          expect(contrast(getVariable(ink),getVariable(surface))).toBeGreaterThanOrEqual(4.5);
        }
      }
      expect(contrast(getVariable("--mh-focus"), "#ffffff")).toBeGreaterThanOrEqual(3);
    }
  });
});
