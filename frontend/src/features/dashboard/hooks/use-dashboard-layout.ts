import { useCallback, useMemo, useState } from "react";

export const DASHBOARD_LAYOUT_STORAGE_KEY = "codex-lb-dashboard-section-layout:v1";

export const DASHBOARD_SECTION_IDS = ["stats", "usage", "accounts", "requests"] as const;

export type DashboardSectionId = (typeof DASHBOARD_SECTION_IDS)[number];

export type DashboardLayoutSection = {
  id: DashboardSectionId;
  visible: boolean;
};

export type DashboardLayout = {
  sections: DashboardLayoutSection[];
  visibleCount: number;
  isSectionVisible: (id: DashboardSectionId) => boolean;
  toggleSection: (id: DashboardSectionId) => void;
  moveSection: (id: DashboardSectionId, direction: -1 | 1) => void;
  restoreDefaultLayout: () => void;
  isCustomized: boolean;
};

function defaultSections(): DashboardLayoutSection[] {
  return DASHBOARD_SECTION_IDS.map((id) => ({ id, visible: true }));
}

function isDashboardSectionId(value: unknown): value is DashboardSectionId {
  return typeof value === "string" && DASHBOARD_SECTION_IDS.includes(value as DashboardSectionId);
}

/**
 * Normalizes an arbitrary stored layout into the canonical section list:
 * unknown ids are dropped, sections added by later releases are appended as
 * visible, duplicates collapse to their first occurrence, and at least one
 * section always stays visible so the dashboard never renders empty.
 */
function normalizeSections(value: unknown): DashboardLayoutSection[] | null {
  if (!Array.isArray(value)) {
    return null;
  }

  const sections: DashboardLayoutSection[] = [];
  const seen = new Set<DashboardSectionId>();
  for (const entry of value) {
    if (typeof entry !== "object" || entry === null) {
      continue;
    }
    const { id, visible } = entry as { id?: unknown; visible?: unknown };
    if (!isDashboardSectionId(id) || seen.has(id)) {
      continue;
    }
    seen.add(id);
    sections.push({ id, visible: visible !== false });
  }

  for (const id of DASHBOARD_SECTION_IDS) {
    if (!seen.has(id)) {
      sections.push({ id, visible: true });
    }
  }

  if (sections.length === 0) {
    return null;
  }
  if (!sections.some((section) => section.visible)) {
    sections[0] = { ...sections[0], visible: true };
  }
  return sections;
}

function loadSections(): DashboardLayoutSection[] {
  if (typeof window === "undefined") {
    return defaultSections();
  }

  try {
    const stored = window.localStorage.getItem(DASHBOARD_LAYOUT_STORAGE_KEY);
    if (!stored) {
      return defaultSections();
    }
    return normalizeSections(JSON.parse(stored)) ?? defaultSections();
  } catch {
    return defaultSections();
  }
}

function persistSections(sections: DashboardLayoutSection[]): void {
  if (typeof window === "undefined") {
    return;
  }

  try {
    window.localStorage.setItem(DASHBOARD_LAYOUT_STORAGE_KEY, JSON.stringify(sections));
  } catch {
    // Browser storage may be unavailable in private or locked-down sessions.
  }
}

export function useDashboardLayout(): DashboardLayout {
  const [sections, setSections] = useState<DashboardLayoutSection[]>(loadSections);

  const toggleSection = useCallback((id: DashboardSectionId) => {
    setSections((current) => {
      const target = current.find((section) => section.id === id);
      if (!target) {
        return current;
      }
      // The last visible section stays visible so the dashboard never renders empty.
      if (target.visible && current.filter((section) => section.visible).length === 1) {
        return current;
      }
      const next = current.map((section) =>
        section.id === id ? { ...section, visible: !section.visible } : section,
      );
      persistSections(next);
      return next;
    });
  }, []);

  const moveSection = useCallback((id: DashboardSectionId, direction: -1 | 1) => {
    setSections((current) => {
      const index = current.findIndex((section) => section.id === id);
      const targetIndex = index + direction;
      if (index === -1 || targetIndex < 0 || targetIndex >= current.length) {
        return current;
      }
      const next = [...current];
      const [moved] = next.splice(index, 1);
      next.splice(targetIndex, 0, moved);
      persistSections(next);
      return next;
    });
  }, []);

  const restoreDefaultLayout = useCallback(() => {
    const next = defaultSections();
    persistSections(next);
    setSections(next);
  }, []);

  const visibleCount = sections.filter((section) => section.visible).length;
  const isSectionVisible = useCallback(
    (id: DashboardSectionId) => sections.some((section) => section.id === id && section.visible),
    [sections],
  );
  const isCustomized = useMemo(
    () =>
      sections.some(
        (section, index) => section.visible !== true || section.id !== DASHBOARD_SECTION_IDS[index],
      ),
    [sections],
  );

  return {
    sections,
    visibleCount,
    isSectionVisible,
    toggleSection,
    moveSection,
    restoreDefaultLayout,
    isCustomized,
  };
}
