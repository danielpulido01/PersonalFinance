import { CoverageFloor } from "../../shared/ui/Mosaic";
import type { CoverageTile } from "../../shared/ui/mosaicTiles";
import { errorText } from "../../shared/errors";
import { accountLabels, describeMissing } from "./missing";
import { reasonLabel } from "../../shared/format/reasons";
import { ReasonBadge } from "../../shared/ui/values";
import { Skeleton } from "../../shared/ui/Skeleton";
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
export function NetWorthCard({
  report,
  isPending,
  error,
}: {
  report: NetWorthReport | undefined;
  isPending: boolean;
  error: unknown;
}) {
  if (isPending) {
    return (
      <section className="card card-lead" aria-labelledby="nw-title">
        <h2 id="nw-title">Net worth</h2>
        <Skeleton label="Loading net worth" />
      </section>
    );
  }
  if (error || !report) {
    return (
      <section className="card card-lead" aria-labelledby="nw-title">
        <h2 id="nw-title">Net worth</h2>
        <p role="alert" className="error">
          Net worth could not be loaded: {errorText(error)}
        </p>
      </section>
    );
  }
  const total = report.totals.net_worth;
  const partial = report.status === "partial" || total?.status !== "complete";
  const currency = report.report_currency;
  const labels = accountLabels(report);
  return (
    <section
      className={`card card-lead ${partial ? "card-partial" : "card-complete"}`}
      aria-labelledby="nw-title"
      data-status={partial ? "partial" : "complete"}
    >
      <h2 id="nw-title">
        Net worth {partial && <span className="badge badge-partial">Partial</span>}
      </h2>
      <p className="headline-value">
        <TotalValue total={total} currency={currency} />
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
    </section>
  );
}
