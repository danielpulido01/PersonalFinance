import { useQuery } from "@tanstack/react-query";
import type { HoldingsRead } from "../../api/generated/api.schemas";
import {
  getGetHoldingsQueryOptions,
  getGetPortfolioPerformanceQueryOptions,
} from "../../api/generated/portfolio";

export type {
  AllocationItemRead as AllocationItem,
  AllocationRead as Allocation,
  HoldingRead as Holding,
  HoldingsRead as HoldingsReport,
  PerformanceMetricRead as PerformanceMetric,
  PerformanceRead as PerformanceReport,
  TwrRead as TwrMetric,
} from "../../api/generated/api.schemas";
export type HoldingsMissingInput = HoldingsRead["missing_inputs"][number];

// These reports need a currency. Without one the query is off, so the empty text is never sent.

/** Dated market values of every position and broker cash account. */
export function useHoldings(asOf: string, currency: string | null, ready = true) {
  return useQuery(
    getGetHoldingsQueryOptions(
      { as_of: asOf, currency: currency ?? "" },
      { query: { enabled: ready && currency !== null } },
    ),
  );
}

/** Performance over (start, end]: flows, gain, TWR / Modified Dietz, allocation, P&L. */
export function usePerformance(start: string, end: string, currency: string | null, ready = true) {
  return useQuery(
    getGetPortfolioPerformanceQueryOptions(
      { start, end, currency: currency ?? "" },
      { query: { enabled: ready && currency !== null && start < end } },
    ),
  );
}
