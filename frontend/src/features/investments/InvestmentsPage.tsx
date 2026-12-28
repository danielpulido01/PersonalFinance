import { useMemo } from "react";
import { useDateRangeParams } from "../../shared/dateRange";
import { queryState } from "../../shared/asyncState";
import { errorText } from "../../shared/errors";
import { useReportCurrency } from "../../shared/reportCurrency";
import { useToday } from "../../shared/today";
import { DateRangeFilter } from "../../shared/ui/DateRangeFilter";
import { AllocationCard } from "./AllocationCard";
import { useHoldings, usePerformance } from "./api";
import { periodPresets } from "./format";
import { CashTable, HoldingsTable, PortfolioValueCard } from "./HoldingsTable";
import { FlowsGainCard, PerformanceCard } from "./PerformanceCard";
import { PnlCard } from "./PnlCard";

/**
 * Investments: holdings (dated, sourced prices and FX), cash per currency, allocation, net flows
 * vs gain, returns (exact TWR or labeled Modified Dietz) and FIFO P&L, all in the global report
 * currency. The period lives in the URL (`?start=&end=&currency=`); holdings are as of `end`.
 */
export function InvestmentsPage() {
  const { currency, ready, homeError, retryHome } = useReportCurrency();
  const today = useToday();
  const presets = useMemo(() => periodPresets(today), [today]);
  const {
    range: period,
    valid,
    setRange: setPeriod,
  } = useDateRangeParams({
    fallback: presets[2]?.range ?? { start: "", end: "" },
    // The start date is not part of the period, so one day is not a period.
    isValid: (p) => p.start < p.end,
  });

  const holdings = useHoldings(period.end, currency, ready);
  const performance = usePerformance(period.start, period.end, currency, ready);
  const holdingsState = queryState(holdings);
  const performanceState = queryState(
    performance,
    valid ? null : "Choose a start date before the end date.",
  );
  const symbols = useMemo(
    () =>
      new Map(
        (holdings.data?.items ?? [])
          .filter((h) => h.instrument_id && h.symbol)
          .map((h) => [h.instrument_id as string, h.symbol as string]),
      ),
    [holdings.data],
  );

  return (
    <section aria-labelledby="investments-title">
      <header className="page-head">
        <h1 id="investments-title">Investments</h1>
        <p className="muted">
          Reported in <strong>{currency ?? "home currency"}</strong>
        </p>
        <DateRangeFilter
          label="Performance period"
          endLabel="To (as of)"
          range={period}
          onChange={setPeriod}
          presets={presets}
          presetsLabel="Period presets"
        />
      </header>
      {!valid && (
        <p role="alert" className="error">
          The start date must be before the end date.
        </p>
      )}
      {ready && currency === null ? (
        // These reports need a currency (the finance reports default to the home currency).
        <>
          <p role="alert" className="error">
            The home currency could not be loaded: {errorText(homeError)} Choose USD or CRC as the
            report currency, or try again.
          </p>
          <button type="button" onClick={retryHome}>
            Try again
          </button>
        </>
      ) : (
        <div className="overview-grid">
          <PortfolioValueCard state={holdingsState} />
          <FlowsGainCard state={performanceState} />
          <HoldingsTable state={holdingsState} />
          <CashTable state={holdingsState} />
          <AllocationCard state={performanceState} />
          <PerformanceCard state={performanceState} />
          <PnlCard state={performanceState} symbols={symbols} />
        </div>
      )}
      {/* TODO(WI-S03): deeper returns (MWR/XIRR, volatility, drawdown, benchmark) plug in here. */}
    </section>
  );
}
