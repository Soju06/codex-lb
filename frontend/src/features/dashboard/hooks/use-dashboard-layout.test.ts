import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import {
  DASHBOARD_LAYOUT_STORAGE_KEY,
  DASHBOARD_SECTION_IDS,
  useDashboardLayout,
} from "./use-dashboard-layout";

function storedSections(): unknown {
  const raw = window.localStorage.getItem(DASHBOARD_LAYOUT_STORAGE_KEY);
  return raw === null ? null : JSON.parse(raw);
}

describe("useDashboardLayout", () => {
  beforeEach(() => {
    window.localStorage.removeItem(DASHBOARD_LAYOUT_STORAGE_KEY);
  });

  it("defaults to every section visible in canonical order", () => {
    const { result } = renderHook(() => useDashboardLayout());

    expect(result.current.sections).toEqual(
      DASHBOARD_SECTION_IDS.map((id) => ({ id, visible: true })),
    );
    expect(result.current.visibleCount).toBe(DASHBOARD_SECTION_IDS.length);
    expect(result.current.isCustomized).toBe(false);
  });

  it("hides a section and persists the change", () => {
    const { result } = renderHook(() => useDashboardLayout());

    act(() => {
      result.current.toggleSection("stats");
    });

    expect(result.current.isSectionVisible("stats")).toBe(false);
    expect(result.current.visibleCount).toBe(DASHBOARD_SECTION_IDS.length - 1);
    expect(storedSections()).toEqual([
      { id: "stats", visible: false },
      { id: "usage", visible: true },
      { id: "accounts", visible: true },
      { id: "requests", visible: true },
    ]);
  });

  it("keeps the last visible section visible", () => {
    const { result } = renderHook(() => useDashboardLayout());

    act(() => {
      result.current.toggleSection("stats");
      result.current.toggleSection("usage");
      result.current.toggleSection("accounts");
    });
    expect(result.current.visibleCount).toBe(1);

    act(() => {
      result.current.toggleSection("requests");
    });

    expect(result.current.visibleCount).toBe(1);
    expect(result.current.isSectionVisible("requests")).toBe(true);
  });

  it("moves a section within the stored order", () => {
    const { result } = renderHook(() => useDashboardLayout());

    act(() => {
      result.current.moveSection("requests", -1);
    });

    expect(result.current.sections.map((section) => section.id)).toEqual([
      "stats",
      "usage",
      "requests",
      "accounts",
    ]);
    expect(storedSections()).toEqual([
      { id: "stats", visible: true },
      { id: "usage", visible: true },
      { id: "requests", visible: true },
      { id: "accounts", visible: true },
    ]);
  });

  it("ignores moves past the edges", () => {
    const { result } = renderHook(() => useDashboardLayout());

    act(() => {
      result.current.moveSection("stats", -1);
      result.current.moveSection("requests", 1);
    });

    expect(result.current.sections.map((section) => section.id)).toEqual([
      "stats",
      "usage",
      "accounts",
      "requests",
    ]);
  });

  it("restores the default layout after customization", () => {
    const { result } = renderHook(() => useDashboardLayout());

    act(() => {
      result.current.toggleSection("usage");
      result.current.moveSection("accounts", -1);
    });
    expect(result.current.isCustomized).toBe(true);

    act(() => {
      result.current.restoreDefaultLayout();
    });

    expect(result.current.sections).toEqual(
      DASHBOARD_SECTION_IDS.map((id) => ({ id, visible: true })),
    );
    expect(result.current.isCustomized).toBe(false);
  });

  it("persists the layout across remounts", () => {
    const first = renderHook(() => useDashboardLayout());

    act(() => {
      first.result.current.toggleSection("stats");
      first.result.current.moveSection("requests", -1);
    });
    first.unmount();

    const restored = renderHook(() => useDashboardLayout());
    expect(restored.result.current.sections.map((section) => section.id)).toEqual([
      "stats",
      "usage",
      "requests",
      "accounts",
    ]);
    expect(restored.result.current.isSectionVisible("stats")).toBe(false);
  });

  it.each([
    "{not-json",
    JSON.stringify({ sections: "nope" }),
    JSON.stringify({ sections: [] }),
    JSON.stringify({}),
  ])("falls back to the default layout for malformed storage", (stored) => {
    window.localStorage.setItem(DASHBOARD_LAYOUT_STORAGE_KEY, stored);

    const { result } = renderHook(() => useDashboardLayout());

    expect(result.current.sections).toEqual(
      DASHBOARD_SECTION_IDS.map((id) => ({ id, visible: true })),
    );
  });

  it("drops unknown ids and appends sections missing from storage", () => {
    window.localStorage.setItem(
      DASHBOARD_LAYOUT_STORAGE_KEY,
      JSON.stringify([
        { id: "retired-section", visible: true },
        { id: "accounts", visible: false },
        { id: "accounts", visible: true },
      ]),
    );

    const { result } = renderHook(() => useDashboardLayout());

    expect(result.current.sections).toEqual([
      { id: "accounts", visible: false },
      { id: "stats", visible: true },
      { id: "usage", visible: true },
      { id: "requests", visible: true },
    ]);
  });

  it("forces one visible section when storage hides everything", () => {
    window.localStorage.setItem(
      DASHBOARD_LAYOUT_STORAGE_KEY,
      JSON.stringify([
        { id: "requests", visible: false },
        { id: "stats", visible: false },
        { id: "usage", visible: false },
        { id: "accounts", visible: false },
      ]),
    );

    const { result } = renderHook(() => useDashboardLayout());

    expect(result.current.sections).toEqual([
      { id: "requests", visible: true },
      { id: "stats", visible: false },
      { id: "usage", visible: false },
      { id: "accounts", visible: false },
    ]);
    expect(result.current.visibleCount).toBe(1);
  });
});
