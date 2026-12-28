import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import { workspaceQuery } from "../api/queries/workspace";
import { usePatchSearchParams } from "./searchParams";

/** Report currencies the finance API supports (USD/CRC rate = CRC per USD). */
export const REPORT_CURRENCIES = ["USD", "CRC"] as const;
export type ReportCurrency = (typeof REPORT_CURRENCIES)[number];

/** The URL search parameter that carries the global report currency. */
export const CURRENCY_PARAM = "currency";

export function parseReportCurrency(value: string | null | undefined): ReportCurrency | null {
  return REPORT_CURRENCIES.find((c) => c === value) ?? null;
}

/**
 * The global report currency. It lives only in the URL (`?currency=CRC`) and in memory, never in
 * localStorage. Without a valid URL value the workspace home currency applies; until the workspace
 * is known it is `null` (the API then also uses the home currency).
 */
export function useReportCurrency(): {
  currency: ReportCurrency | null;
  explicit: boolean;
  /** False only while the default (home) currency is still being looked up. */
  ready: boolean;
  /** Why the home currency could not be loaded, if it was needed and failed. */
  homeError: Error | null;
  retryHome: () => void;
  setCurrency: (next: ReportCurrency) => void;
} {
  const [params] = useSearchParams();
  const patchParams = usePatchSearchParams();
  const workspace = useQuery(workspaceQuery());
  const fromUrl = parseReportCurrency(params.get(CURRENCY_PARAM));
  const home = parseReportCurrency(workspace.data?.home_currency);
  return {
    currency: fromUrl ?? home,
    explicit: fromUrl !== null,
    ready: fromUrl !== null || !workspace.isPending,
    homeError: fromUrl === null && home === null ? workspace.error : null,
    retryHome: () => void workspace.refetch(),
    setCurrency: (next) => {
      patchParams({ [CURRENCY_PARAM]: next }, { replace: true });
    },
  };
}
