import { useMemo } from "react";
import { useDateRangeParams } from "../../shared/dateRange";
import { InputError } from "../../shared/errors";
import { useReportCurrency } from "../../shared/reportCurrency";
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
  const { currency, ready } = useReportCurrency();
  const today = useMemo(() => new Date(), []);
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
  const waiting = !ready || currency === null;
  const hPending = waiting || holdings.isPending;
  const pPending = valid && (waiting || performance.isPending);
  const pError = valid
    ? performance.error
    : new InputError("Choose a start date before the end date.");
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
      <div className="overview-grid">
        <PortfolioValueCard report={holdings.data} isPending={hPending} error={holdings.error} />
        <FlowsGainCard report={performance.data} isPending={pPending} error={pError} />
        <HoldingsTable report={holdings.data} isPending={hPending} error={holdings.error} />
        <CashTable report={holdings.data} isPending={hPending} error={holdings.error} />
        <AllocationCard
          allocation={performance.data?.allocation}
          currency={performance.data?.report_currency}
          isPending={pPending}
          error={pError}
        />
        <PerformanceCard report={performance.data} isPending={pPending} error={pError} />
        <PnlCard report={performance.data} symbols={symbols} isPending={pPending} error={pError} />
      </div>
      {/* TODO(WI-S03): deeper returns (MWR/XIRR, volatility, drawdown, benchmark) plug in here. */}
    </section>
  );
}
