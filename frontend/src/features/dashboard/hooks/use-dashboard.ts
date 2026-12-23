import { isSnapshotWarming } from "@/schemas/read-snapshot";
import { useQuery } from "@tanstack/react-query";

import {
  getDashboardOverview,
  getDashboardProjections,
  getDashboardRequestActivity,
} from "@/features/dashboard/api";
import {
  DEFAULT_OVERVIEW_TIMEFRAME,
  type OverviewTimeframe,
} from "@/features/dashboard/schemas";
import { useDashboardPreferencesStore } from "@/hooks/use-dashboard-preferences";
import { getBrowserReportsTimeZone } from "@/features/reports/date";

export function useDashboard(timeframe: OverviewTimeframe = DEFAULT_OVERVIEW_TIMEFRAME) {
  const refreshSeconds = useDashboardPreferencesStore((state) => state.refreshSeconds);
  return useQuery({
    queryKey: ["dashboard", "overview", timeframe],
    queryFn: () => getDashboardOverview({ timeframe }),
    refetchInterval: (query) => isSnapshotWarming(query.state.error) ? 2_000 : refreshSeconds * 1_000,
    // Keep quota cards current when the dashboard is left open in another tab.
    refetchIntervalInBackground: true,
    refetchOnWindowFocus: true,
    retry: (count, error) => !isSnapshotWarming(error) && count < 3,
  });
}

export function useDashboardProjections(enabled = true) {
  const refreshSeconds = useDashboardPreferencesStore((state) => state.refreshSeconds);
  return useQuery({
    queryKey: ["dashboard", "projections"],
    queryFn: getDashboardProjections,
    enabled,
    refetchInterval: (query) => isSnapshotWarming(query.state.error) ? 2_000 : refreshSeconds * 1_000,
    refetchIntervalInBackground: true,
    refetchOnWindowFocus: true,
    retry: (count, error) => !isSnapshotWarming(error) && count < 3,
  });
}

export function useDashboardRequestActivity(
  enabled = false,
  timeZone = getBrowserReportsTimeZone() ?? "UTC",
) {
  return useQuery({
    queryKey: ["dashboard", "request-activity", timeZone],
    queryFn: () => getDashboardRequestActivity({ timezone: timeZone }),
    enabled,
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  });
}
