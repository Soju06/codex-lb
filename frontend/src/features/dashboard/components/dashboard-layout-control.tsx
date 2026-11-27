import { ArrowDown, ArrowUp, LayoutGrid, RotateCcw } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { DashboardLayout } from "@/features/dashboard/hooks/use-dashboard-layout";
import { cn } from "@/lib/utils";

const ICON_BUTTON_CLASS =
  "inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground disabled:pointer-events-none disabled:opacity-40";

export type DashboardLayoutControlProps = {
  layout: DashboardLayout;
};

export function DashboardLayoutControl({ layout }: DashboardLayoutControlProps) {
  const { t } = useTranslation();
  const { sections, visibleCount, toggleSection, moveSection, restoreDefaultLayout, isCustomized } =
    layout;

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label={t("dashboard.layout.trigger")}
          title={t("dashboard.layout.trigger")}
        >
          <LayoutGrid className="mr-2 h-4 w-4" aria-hidden="true" />
          {t("dashboard.layout.trigger")}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-72 p-2">
        <p className="px-2 pb-1.5 text-xs font-medium text-muted-foreground">
          {t("dashboard.layout.title")}
        </p>
        <div className="space-y-0.5">
          {sections.map((section, index) => {
            const label = t(`dashboard.layout.sections.${section.id}`);
            const isLastVisible = section.visible && visibleCount === 1;
            return (
              <div
                key={section.id}
                data-testid={`dashboard-layout-row-${section.id}`}
                className="flex items-center gap-1 rounded-md px-1 py-0.5 hover:bg-accent/50"
              >
                <label className="flex flex-1 cursor-pointer items-center gap-2 px-1 py-1 text-sm">
                  <Checkbox
                    checked={section.visible}
                    disabled={isLastVisible}
                    onCheckedChange={() => toggleSection(section.id)}
                    aria-label={label}
                    title={isLastVisible ? t("dashboard.layout.lastVisibleHint") : undefined}
                  />
                  <span className="truncate">{label}</span>
                </label>
                <button
                  type="button"
                  className={ICON_BUTTON_CLASS}
                  aria-label={t("dashboard.layout.moveUp")}
                  title={t("dashboard.layout.moveUp")}
                  disabled={index === 0}
                  onClick={() => moveSection(section.id, -1)}
                >
                  <ArrowUp className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  className={cn(ICON_BUTTON_CLASS)}
                  aria-label={t("dashboard.layout.moveDown")}
                  title={t("dashboard.layout.moveDown")}
                  disabled={index === sections.length - 1}
                  onClick={() => moveSection(section.id, 1)}
                >
                  <ArrowDown className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            );
          })}
        </div>
        <div className="mt-1 border-t pt-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="w-full justify-start px-2"
            disabled={!isCustomized}
            onClick={restoreDefaultLayout}
          >
            <RotateCcw className="mr-2 h-4 w-4" aria-hidden="true" />
            {t("dashboard.layout.restoreDefault")}
          </Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}
