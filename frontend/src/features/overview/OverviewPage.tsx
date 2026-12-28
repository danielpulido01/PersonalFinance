import { useMemo } from "react";
import { useHealth } from "../../api/health";
import { useDateRangeParams, type RangePreset } from "../../shared/dateRange";
import { InputError } from "../../shared/errors";
import { useReportCurrency } from "../../shared/reportCurrency";
import { buildAlerts } from "./alerts";
import { useCashFlow, useNetWorth, useReconciliations } from "./api";
import { BalancesTable } from "./BalancesTable";
import { CashFlowTrend, SavingsRateCard } from "./CashFlowTrend";
import { DataQualityAlerts } from "./DataQualityAlerts";
import { defaultRange } from "./format";
import { isoDate } from "../../shared/format/dates";
import { NetWorthCard } from "./NetWorthCard";

function presetsFor(today: Date): RangePreset[] {
  const end = isoDate(today);
  const back = (months: number) => ({
    start: isoDate(new Date(today.getFullYear(), today.getMonth() - (months - 1), 1)),
    end,
  });
  return [
    { label: "3M", range: back(3) },
    { label: "6M", range: back(6) },
    { label: "12M", range: back(12) },
    { label: "YTD", range: { start: isoDate(new Date(today.getFullYear(), 0, 1)), end } },
  ];
}

/**
 * Overview: net worth (or partial), monthly cash-flow trend, savings rate, balances and debts by
 * account, and data-quality alerts, all in the global report currency. The date range and the
 * currency live in the URL (`?start=&end=&currency=`), never in localStorage.
 */
export function OverviewPage() {
  const { currency, ready } = useReportCurrency();
  const today = useMemo(() => new Date(), []);
  const { range, valid, setRange } = useDateRangeParams({
    fallback: defaultRange(today),
    // Both ends are included, so one day is a range.
    isValid: (r) => r.start <= r.end,
  });

  const cashFlow = useCashFlow(range.start, range.end, currency, ready);
  const netWorth = useNetWorth(currency, ready);
  const recon = useReconciliations();
  const health = useHealth();
  const alerts = buildAlerts(cashFlow.data, netWorth.data, recon.results);
  const cfPending = valid && (!ready || cashFlow.isPending);
  const cfError = valid
    ? cashFlow.error
    : new InputError("Choose a start date on or before the end date.");
  let apiStatus: string;
  if (health.isPending) apiStatus = "Checking API...";
  else if (health.isError) apiStatus = "API unavailable";
  else apiStatus = `API ${health.data.status} (v${health.data.version})`;
  const nwPending = !ready || netWorth.isPending;

  return (
    <section aria-labelledby="overview-title">
      <header className="page-head">
        <h1 id="overview-title">Overview</h1>
        <p className="muted">
          Reported in <strong>{currency ?? "home currency"}</strong>
        </p>
      </header>
      <div className="overview-grid">
        <NetWorthCard report={netWorth.data} isPending={nwPending} error={netWorth.error} />
        <SavingsRateCard report={cashFlow.data} isPending={cfPending} error={cfError} />
        <CashFlowTrend
          report={cashFlow.data}
          isPending={cfPending}
          error={cashFlow.error}
          range={range}
          validRange={valid}
          onRangeChange={setRange}
          presets={presetsFor(today)}
        />
        <DataQualityAlerts
          alerts={alerts}
          loading={cfPending || nwPending || recon.results.some((r) => r.isPending)}
          reconciliationFailed={recon.failed || recon.results.some((r) => r.isError)}
        />
        <BalancesTable
          report={netWorth.data}
          isPending={nwPending}
          error={netWorth.error}
          reconciliations={recon.results}
        />
      </div>
      <p role="status" className="muted page-foot">
        {apiStatus}
      </p>
    </section>
  );
}
