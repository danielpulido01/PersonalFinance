import { useIssuerFacts, type AnnualValue, type IssuerFacts, type WatchlistItem } from "./api";
import { errorText } from "../../shared/errors";
import { formatDecimal } from "../../shared/format/money";

const METRICS = [
  { key: "revenue", label: "Revenue" },
  { key: "net_income", label: "Net income" },
  { key: "operating_cash_flow", label: "Operating cash flow" },
  { key: "capex", label: "Capital expenditures" },
] as const;

/** Fiscal years shown per issuer (most recent first). */
const YEARS = 3;

function ValueCell({ value }: { value: AnnualValue | undefined }) {
  if (!value || value.status === "unavailable" || value.value === null) {
    return (
      <span className="badge badge-missing" title={value?.reason ?? "No comparable fact"}>
        Unavailable
      </span>
    );
  }
  if (value.status === "conflict") {
    return (
      <span className="badge badge-missing" title={value.reason ?? "Conflicting facts"}>
        Conflict
      </span>
    );
  }
  const filed = value.latest?.filed;
  return (
    <span>
      {formatDecimal(value.value)}
      <br />
      <small className="muted">
        FY ended {value.period_end}
        {filed ? ` · filed ${filed}` : ""}
        {value.latest ? ` · ${value.latest.form}` : ""}
      </small>
      {value.restated && (
        <>
          {" "}
          <span
            className="badge badge-restated"
            title={
              value.original?.value
                ? `Originally reported ${formatDecimal(value.original.value)} (filed ${value.original.filed})`
                : "Restated"
            }
          >
            Restated
          </span>
          {value.original?.value && (
            <small className="muted"> (originally {formatDecimal(value.original.value)})</small>
          )}
        </>
      )}
      {value.definition_changed && (
        <>
          {" "}
          <span className="badge" title="The reporting tag changed between filings">
            Tag changed
          </span>
        </>
      )}
    </span>
  );
}

function issuerRow(facts: IssuerFacts, metricKey: string) {
  const metric = facts.metrics.find((m) => m.metric === metricKey);
  const values = [...(metric?.values ?? [])]
    .sort((a, b) => b.period_end.localeCompare(a.period_end))
    .slice(0, YEARS);
  return { metric, values };
}

export function MetricComparison({ issuers }: { issuers: WatchlistItem[] }) {
  const synced = issuers.filter((i) => i.last_synced_at);
  const results = useIssuerFacts(synced.map((i) => i.cik));
  if (synced.length === 0) {
    return (
      <section aria-labelledby="metrics-title" className="research-panel">
        <h2 id="metrics-title">Annual metric comparison</h2>
        <p>Sync a watchlist issuer to compare annual US-GAAP metrics.</p>
      </section>
    );
  }
  const loaded = results.flatMap((r) => (r.data ? [r.data] : []));
  return (
    <section aria-labelledby="metrics-title" className="research-panel">
      <h2 id="metrics-title">Annual metric comparison</h2>
      <p className="muted">
        Annual 10-K values (USD) from SEC XBRL company facts, latest filed version per fiscal year.
        Missing facts are shown as unavailable, never as zero.
      </p>
      {results.some((r) => r.isPending) && <p>Loading metrics…</p>}
      {results.map((r, i) =>
        r.isError ? (
          <p role="alert" className="error" key={synced[i]?.cik ?? i}>
            {synced[i]?.cik}: {errorText(r.error)}
          </p>
        ) : null,
      )}
      {loaded.length > 0 &&
        METRICS.map((m) => (
          <div className="table-scroll" key={m.key}>
            <table className="data-table metrics" aria-label={m.label}>
              <caption>{m.label}</caption>
              <thead>
                <tr>
                  <th scope="col">Issuer</th>
                  {Array.from({ length: YEARS }, (_, i) => (
                    <th scope="col" key={i}>
                      {i === 0 ? "Latest fiscal year" : `Fiscal year −${i}`}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {loaded.map((facts) => {
                  const { metric, values } = issuerRow(facts, m.key);
                  return (
                    <tr key={facts.cik}>
                      <th scope="row">
                        {facts.name}
                        {metric?.status === "unavailable" && (
                          <>
                            {" "}
                            <span className="badge badge-missing">Unavailable</span>
                          </>
                        )}
                      </th>
                      {Array.from({ length: YEARS }, (_, i) => (
                        <td key={i}>
                          <ValueCell value={values[i]} />
                        </td>
                      ))}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ))}
    </section>
  );
}
