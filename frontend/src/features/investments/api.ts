import { useQuery } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { components } from "../../api/schema";

type S = components["schemas"];
export type HoldingsReport = S["HoldingsRead"];
export type Holding = S["HoldingRead"];
export type PerformanceReport = S["PerformanceRead"];
export type PerformanceMetric = S["PerformanceMetricRead"];
export type TwrMetric = S["TwrRead"];
export type DietzMetric = S["DietzRead"];
export type Allocation = S["AllocationRead"];
export type AllocationItem = S["AllocationItemRead"];
export type Flows = S["FlowsRead"];
export type Pnl = S["PnlRead"];

const KEY = "portfolio";

/** GET /portfolio/holdings: dated market values of every position and broker cash account. */
export function useHoldings(asOf: string, currency: string | null, ready = true) {
  return useQuery({
    queryKey: [KEY, "holdings", asOf, currency],
    queryFn: () =>
      api.get<HoldingsReport>("/portfolio/holdings", { query: { as_of: asOf, currency } }),
    enabled: ready && currency !== null,
    retry: false,
  });
}

/** GET /portfolio/performance over (start, end]: flows, gain, TWR / Modified Dietz, allocation, P&L. */
export function usePerformance(
  start: string,
  end: string,
  currency: string | null,
  ready = true,
) {
  return useQuery({
    queryKey: [KEY, "performance", start, end, currency],
    queryFn: () =>
      api.get<PerformanceReport>("/portfolio/performance", { query: { start, end, currency } }),
    enabled: ready && currency !== null && start < end,
    retry: false,
  });
}
