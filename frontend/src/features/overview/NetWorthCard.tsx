import { errorText } from "./errors";
import { accountLabels, describeMissing } from "./missing";
import { ReasonBadge, Skeleton, TotalValue } from "./parts";
import type { NetWorthReport } from "./api";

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
      <section className="card" aria-labelledby="nw-title">
        <h2 id="nw-title">Net worth</h2>
        <Skeleton label="Loading net worth" />
      </section>
    );
  }
  if (error || !report) {
    return (
      <section className="card" aria-labelledby="nw-title">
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
      className={`card ${partial ? "card-partial" : "card-complete"}`}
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
      <dl className="counters">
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
        <details open={partial}>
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
