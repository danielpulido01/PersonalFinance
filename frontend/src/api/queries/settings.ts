import { queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";

export type SettingsOverview = components["schemas"]["SettingsOverview"];

export const SETTINGS_KEY = ["settings"] as const;

/** Local controls, secret status, data freshness, backups and retention. */
export function settingsOverviewQuery() {
  return queryOptions({
    queryKey: [...SETTINGS_KEY, "overview"],
    queryFn: () => api.get<SettingsOverview>("/settings"),
  });
}
