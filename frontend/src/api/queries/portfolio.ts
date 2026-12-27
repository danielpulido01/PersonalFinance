import { queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";

type S = components["schemas"];
export type HoldingsReport = S["HoldingsRead"];
export type PerformanceReport = S["PerformanceRead"];

export const PORTFOLIO_KEY = ["portfolio"] as const;

/** GET /portfolio/holdings: dated market values of every position and broker cash account. */
export function holdingsQuery(asOf: string, currency: string | null) {
  return queryOptions({
    queryKey: [...PORTFOLIO_KEY, "holdings", { asOf, currency }],
    queryFn: () =>
      api.get<HoldingsReport>("/portfolio/holdings", { query: { as_of: asOf, currency } }),
  });
}

/** GET /portfolio/performance over (start, end]: flows, gain, TWR / Modified Dietz, allocation, P&L. */
export function performanceQuery(start: string, end: string, currency: string | null) {
  return queryOptions({
    queryKey: [...PORTFOLIO_KEY, "performance", { start, end, currency }],
    queryFn: () =>
      api.get<PerformanceReport>("/portfolio/performance", { query: { start, end, currency } }),
  });
}
