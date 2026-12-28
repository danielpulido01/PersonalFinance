import { useQuery } from "@tanstack/react-query";
import { holdingsQuery, performanceQuery } from "../../api/queries/portfolio";
import type { components } from "../../api/schema";

type S = components["schemas"];
export type HoldingsReport = S["HoldingsRead"];
export type Holding = S["HoldingRead"];
export type HoldingsMissingInput = HoldingsReport["missing_inputs"][number];
export type PerformanceReport = S["PerformanceRead"];
export type PerformanceMetric = S["PerformanceMetricRead"];
export type TwrMetric = S["TwrRead"];
export type DietzMetric = S["DietzRead"];
export type Allocation = S["AllocationRead"];
export type AllocationItem = S["AllocationItemRead"];
export type Flows = S["FlowsRead"];
export type Pnl = S["PnlRead"];

export function useHoldings(asOf: string, currency: string | null, ready = true) {
  return useQuery({ ...holdingsQuery(asOf, currency), enabled: ready && currency !== null });
}

export function usePerformance(start: string, end: string, currency: string | null, ready = true) {
  return useQuery({
    ...performanceQuery(start, end, currency),
    enabled: ready && currency !== null && start < end,
  });
}
