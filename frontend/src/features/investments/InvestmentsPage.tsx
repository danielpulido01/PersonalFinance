import { useMemo } from "react";
import { useSearchParams } from "react-router";
import { InputError } from "../../shared/errors";
import { useReportCurrency } from "../../shared/reportCurrency";
import { isIsoDate } from "../../shared/format/dates";
import { AllocationCard } from "./AllocationCard";
import { useHoldings, usePerformance } from "./api";
import { periodPresets, type Period } from "./format";
import { CashTable, HoldingsTable, PortfolioValueCard } from "./HoldingsTable";
import { FlowsGainCard, PerformanceCard } from "./PerformanceCard";
import { PnlCard } from "./PnlCard";

/**
 * Investments: holdings (dated, sourced prices and FX), cash per currency, allocation, net flows
 * vs gain, returns (exact TWR or labeled Modified Dietz) and FIFO P&L, all in the global report
 * currency. The period lives in the URL (`?start=&end=&currency=`); holdings are as of `end`.
 */
export function InvestmentsPage() {
  const [params, setParams] = useSearchParams();
  const { currency, ready } = useReportCurrency();
  const today = useMemo(() => new Date(), []);
  const presets = useMemo(() => periodPresets(today), [today]);
  const fallback = presets[2]?.period ?? { start: "", end: "" };
  const startParam = params.get("start");
  const endParam = params.get("end");
  const period: Period = {
    start: isIsoDate(startParam) ? startParam : fallback.start,
    end: isIsoDate(endParam) ? endParam : fallback.end,
  };
  const invalid = period.start >= period.end;

  function setPeriod(next: Period) {
    setParams(
      (prev) => {
        const out = new URLSearchParams(prev);
        out.set("start", next.start);
        out.set("end", next.end);
        return out;
      },
      { replace: true },
    );
  }

  const holdings = useHoldings(period.end, currency, ready);
  const performance = usePerformance(period.start, period.end, currency, ready);
  const waiting = !ready || currency === null;
  const hPending = waiting || holdings.isPending;
  const pPending = !invalid && (waiting || performance.isPending);
  const pError = invalid
    ? new InputError("Choose a start date before the end date.")
    : performance.error;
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
        <form
          className="inline-form range-filter"
          aria-label="Performance period"
          onSubmit={(e) => {
            e.preventDefault();
          }}
        >
          <label>
            From{" "}
            <input
              type="date"
              value={period.start}
              onChange={(e) => {
                if (e.target.value) setPeriod({ ...period, start: e.target.value });
              }}
            />
          </label>
          <label>
            To (as of){" "}
            <input
              type="date"
              value={period.end}
              onChange={(e) => {
                if (e.target.value) setPeriod({ ...period, end: e.target.value });
              }}
            />
          </label>
          <div role="group" aria-label="Period presets" className="presets">
            {presets.map((p) => (
              <button
                key={p.label}
                type="button"
                aria-pressed={p.period.start === period.start && p.period.end === period.end}
                onClick={() => {
                  setPeriod(p.period);
                }}
              >
                {p.label}
              </button>
            ))}
          </div>
        </form>
      </header>
      {invalid && (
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
