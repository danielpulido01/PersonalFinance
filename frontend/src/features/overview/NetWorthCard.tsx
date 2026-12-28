import type { AsyncState } from "../../shared/asyncState";
import { QuerySection } from "../../shared/ui/QuerySection";
import { CoverageFloor } from "../../shared/ui/Mosaic";
import type { CoverageTile } from "../../shared/ui/mosaicTiles";
import { accountLabels, describeMissing } from "./missing";
import { reasonLabel } from "../../shared/format/reasons";
import { ReasonBadge } from "../../shared/ui/values";
import { TotalValue } from "./parts";
import type { NetWorthItem, NetWorthReport } from "./api";

const MISSING_QUALITY: ReadonlySet<string> = new Set([
  "missing_fx",
  "missing_opening_balance",
  "market_value_unavailable",
]);

function toTile(item: NetWorthItem): CoverageTile {
  const state =
    item.reporting_value === null || MISSING_QUALITY.has(item.quality)
      ? "missing"
      : item.quality === "ok"
        ? "known"
        : "check";
  return {
    id: `${item.account_id}-${item.currency}`,
    label: `${item.account_label}: ${state === "known" ? "known" : reasonLabel(item.reason || item.quality)}`,
    state,
  };
}

/**
 * Net worth as of a date. A partial report is labeled "Partial" with its missing inputs and is
 * never styled as a complete figure.
 */
export function NetWorthCard({ state }: { state: AsyncState<NetWorthReport> }) {
  const report = state.status === "ready" ? state.data : null;
  const partial = report !== null && isPartial(report);
  return (
    <QuerySection
      title={<>Net worth {partial && <span className="badge badge-partial">Partial</span>}</>}
      className={`card card-lead${report ? (partial ? " card-partial" : " card-complete") : ""}`}
      dataStatus={report ? (partial ? "partial" : "complete") : undefined}
      state={state}
      loadingLabel="Loading net worth"
      errorPrefix="Net worth could not be loaded"
    >
      {(loaded) => <NetWorthBody report={loaded} />}
    </QuerySection>
  );
}

function isPartial(report: NetWorthReport): boolean {
  return report.status === "partial" || report.totals.net_worth?.status !== "complete";
}

function NetWorthBody({ report }: { report: NetWorthReport }) {
  const partial = isPartial(report);
  const currency = report.report_currency;
  const labels = accountLabels(report);
  return (
    <>
      <p className="headline-value">
        <TotalValue total={report.totals.net_worth} currency={currency} />
      </p>
      <p className="muted">
        As of {report.as_of} in {currency}
        {partial ? " · known values only; not a complete net worth" : ""}
      </p>
      {report.items.length === 0 && (
        <p className="muted">No balances yet. Import a statement to see net worth.</p>
      )}
      <CoverageFloor tiles={report.items.map(toTile)} noun="balances" />
      <dl className="counters counters-row">
        <dt>Assets</dt>
        <dd>
          <TotalValue total={report.totals.assets} currency={currency} />
        </dd>
        <dt>Cash</dt>
        <dd>
          <TotalValue total={report.totals.cash} currency={currency} />
        </dd>
        <dt>Investments</dt>
        <dd>
          <TotalValue total={report.totals.investments} currency={currency} />
        </dd>
        <dt>Debts</dt>
        <dd>
          <TotalValue total={report.totals.debts} currency={currency} />
        </dd>
      </dl>
      {report.missing_inputs.length > 0 && (
        <details>
          <summary>Missing inputs ({report.missing_inputs.length})</summary>
          <ul className="missing-inputs">
            {report.missing_inputs.map((m, i) => (
              <li key={`${m.kind}-${m.reason}-${m.account_id ?? ""}-${i}`}>
                <ReasonBadge reason={m.reason} /> {describeMissing(m, labels)}
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}
