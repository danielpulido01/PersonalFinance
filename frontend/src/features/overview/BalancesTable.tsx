import type { NetWorthItem, NetWorthReport, ReconciliationResult } from "./api";
import { errorText } from "../../shared/errors";
import { Amount } from "../../shared/ui/values";
import { QualityBadge } from "./parts";
import { Skeleton } from "../../shared/ui/Skeleton";

const GROUPS = [
  { title: "Cash balances", sections: ["cash"] },
  { title: "Debts", sections: ["liabilities"] },
  {
    title: "Other balances",
    sections: ["investments", "other_assets", "in_transit", "unreconciled"],
  },
] as const;

function SourceDates({ item }: { item: NetWorthItem }) {
  const dates: string[] = [];
  if (item.last_posting_date) dates.push(`last posting ${item.last_posting_date}`);
  if (item.opening_anchor_date) dates.push(`opening ${item.opening_anchor_date}`);
  if (item.price_date) dates.push(`price ${item.price_date}`);
  if (item.rate_date) dates.push(`FX ${item.rate_date}`);
  if (dates.length === 0) return <span className="muted">—</span>;
  return <span className="source-dates">{dates.join(" · ")}</span>;
}

function ReconStatus({ result }: { result: ReconciliationResult | undefined }) {
  if (!result) return <span className="muted">n/a</span>;
  if (result.isPending) return <span className="muted">checking…</span>;
  if (result.isError || !result.data) return <span className="muted">unavailable</span>;
  const { status, last_reconciled_date } = result.data;
  return (
    <span>
      <span className={`badge recon-${status}`}>{status}</span>
      {last_reconciled_date ? ` ${last_reconciled_date}` : ""}
    </span>
  );
}

/** Balances and debts by account with their source/as-of dates; unknown values are "—". */
export function BalancesTable({
  report,
  isPending,
  error,
  reconciliations,
}: {
  report: NetWorthReport | undefined;
  isPending: boolean;
  error: unknown;
  reconciliations: ReconciliationResult[];
}) {
  if (isPending) {
    return (
      <section className="card card-wide" aria-labelledby="bal-title">
        <h2 id="bal-title">Balances by account</h2>
        <Skeleton label="Loading balances" lines={4} />
      </section>
    );
  }
  if (error || !report) {
    return (
      <section className="card card-wide" aria-labelledby="bal-title">
        <h2 id="bal-title">Balances by account</h2>
        <p role="alert" className="error">
          Balances could not be loaded: {errorText(error)}
        </p>
      </section>
    );
  }
  const recon = new Map(reconciliations.map((r) => [r.account.id, r]));
  const currency = report.report_currency;
  return (
    <section className="card card-wide" aria-labelledby="bal-title">
      <h2 id="bal-title">Balances by account</h2>
      <p className="muted">
        As of {report.as_of}. Ledger sign: debts are negative. Converted to {currency} as of that
        date.
      </p>
      {report.items.length === 0 && <p className="muted">No accounts with balances yet.</p>}
      {GROUPS.map((g) => {
        const items = report.items.filter((i) =>
          (g.sections as readonly string[]).includes(i.section),
        );
        if (items.length === 0) return null;
        return (
          <div className="table-scroll" key={g.title}>
            <table className="data-table balances">
              <caption>{g.title}</caption>
              <thead>
                <tr>
                  <th scope="col">Account</th>
                  <th scope="col" className="num">
                    Balance
                  </th>
                  <th scope="col" className="num">
                    In {currency}
                  </th>
                  <th scope="col">Source / as-of dates</th>
                  <th scope="col">Quality</th>
                  <th scope="col">Reconciliation</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={`${item.account_id}-${item.currency}`}>
                    <th scope="row">
                      {item.account_label}
                      {!item.included_in_total && <span className="muted"> (not in total)</span>}
                    </th>
                    <td className="num">
                      <Amount
                        value={item.native_balance}
                        currency={item.currency}
                        reason={item.reason}
                      />
                    </td>
                    <td className="num">
                      <Amount
                        value={item.reporting_value}
                        currency={currency}
                        reason={item.reason}
                      />
                    </td>
                    <td>
                      <SourceDates item={item} />
                    </td>
                    <td>
                      <QualityBadge quality={item.quality} reason={item.reason} />
                    </td>
                    <td>
                      <ReconStatus result={recon.get(item.account_id)} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      })}
    </section>
  );
}
