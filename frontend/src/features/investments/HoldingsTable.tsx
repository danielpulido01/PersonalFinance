import { CoverageFloor } from "../../shared/ui/Mosaic";
import type { CoverageTile } from "../../shared/ui/mosaicTiles";
import { formatDecimal } from "../../shared/format/money";
import { errorText } from "../../shared/errors";
import { Amount, MissingValue } from "../../shared/ui/values";
import { Skeleton } from "../../shared/ui/Skeleton";
import type { Holding, HoldingsReport } from "./api";
import { cashByCurrency, holdingBadges, portfolioReason, str } from "./format";
import { Badges, CoverageLabel } from "./parts";

function toTile(h: Holding): CoverageTile {
  const state =
    h.status === "missing" || h.market_value === null
      ? "missing"
      : h.status === "stale"
        ? "check"
        : "known";
  const name = h.kind === "cash" ? `Cash (${h.native_currency})` : (h.symbol ?? "Unknown");
  return {
    id: `${h.account_id}-${h.instrument_id ?? h.native_currency}`,
    label: state === "known" ? `${name}: known` : `${name}: ${holdingBadges(h).join(", ")}`,
    state,
  };
}

function count(coverage: Record<string, unknown>, key: string): number | null {
  const v = coverage[key];
  return typeof v === "number" ? v : null;
}

/** Portfolio value at the as-of date: the total only when complete, otherwise known values + Partial. */
export function PortfolioValueCard({
  report,
  isPending,
  error,
}: {
  report: HoldingsReport | undefined;
  isPending: boolean;
  error: unknown;
}) {
  let body;
  if (isPending) body = <Skeleton label="Loading portfolio value" />;
  else if (error || !report)
    body = (
      <p role="alert" className="error">
        Portfolio value could not be loaded: {errorText(error)}
      </p>
    );
  else {
    const c = report.report_currency;
    const partial = report.status === "partial";
    const valued = count(report.data_coverage, "lines_valued");
    const total = count(report.data_coverage, "lines_total");
    const stale = count(report.data_coverage, "lines_stale");
    body = (
      <>
        <p className="headline-value">
          {report.total !== null ? (
            <Amount value={report.total} currency={c} />
          ) : (
            <>
              <Amount value={report.known_total} currency={c} />{" "}
              <span className="badge badge-partial">Partial</span>
            </>
          )}
        </p>
        <p className="muted">
          As of {report.as_of} in {c}
          {partial ? " · known values only; not a complete portfolio value" : ""}
        </p>
        <CoverageLabel status={report.status}>
          {valued !== null && total !== null ? `${valued} of ${total} lines valued` : ""}
          {stale ? ` · ${stale} stale` : ""}
        </CoverageLabel>
        <CoverageFloor tiles={report.items.map(toTile)} noun="lines" />
        <dl className="counters counters-row">
          <dt>Securities (known)</dt>
          <dd>
            <Amount value={report.known_holdings} currency={c} />
          </dd>
          <dt>Cash (known)</dt>
          <dd>
            <Amount value={report.known_cash} currency={c} />
          </dd>
        </dl>
        {report.missing_inputs.length > 0 && (
          <ul aria-label="Missing inputs" className="missing-list">
            {report.missing_inputs.map((m, i) => (
              <li key={i}>{describePortfolioMissing(m, report.items)}</li>
            ))}
          </ul>
        )}
      </>
    );
  }
  const partial = report?.status === "partial";
  return (
    <section
      className={`card card-lead ${report ? (partial ? "card-partial" : "card-complete") : ""}`}
      aria-labelledby="pv-title"
      data-status={report?.status}
    >
      <h2 id="pv-title">Portfolio value</h2>
      {body}
    </section>
  );
}

function describePortfolioMissing(m: Record<string, unknown>, items: Holding[]): string {
  const kind = str(m.kind, "input");
  if (kind === "price") {
    const symbol =
      items.find((h) => h.instrument_id === m.instrument_id)?.symbol ?? "unknown instrument";
    return `Price: ${portfolioReason(str(m.reason))} · ${symbol}`;
  }
  if (kind === "fx") return `FX rate: missing · ${str(m.pair)} as of ${str(m.as_of)}`;
  return `${kind}: ${portfolioReason(typeof m.reason === "string" ? m.reason : null)}`;
}

/** Securities with quantity, dated/sourced price, FX date, market value and quality badges. */
export function HoldingsTable({
  report,
  isPending,
  error,
}: {
  report: HoldingsReport | undefined;
  isPending: boolean;
  error: unknown;
}) {
  let body;
  if (isPending) body = <Skeleton label="Loading holdings" lines={5} />;
  else if (error || !report)
    body = (
      <p role="alert" className="error">
        Holdings could not be loaded: {errorText(error)}
      </p>
    );
  else {
    const securities = report.items.filter((h) => h.kind === "security");
    const c = report.report_currency;
    body =
      securities.length === 0 ? (
        <p className="muted">
          No security positions as of {report.as_of}. Import a broker statement to see holdings.
        </p>
      ) : (
        <div className="table-scroll">
          <table className="data-table" aria-label="Holdings">
            <thead>
              <tr>
                <th scope="col">Symbol</th>
                <th scope="col">Account</th>
                <th scope="col" className="num">
                  Quantity
                </th>
                <th scope="col" className="num">
                  Price
                </th>
                <th scope="col">Price date · source</th>
                <th scope="col">FX date</th>
                <th scope="col" className="num">
                  Market value ({c})
                </th>
                <th scope="col">Quality</th>
              </tr>
            </thead>
            <tbody>
              {securities.map((h) => (
                <tr key={`${h.account_id}-${h.instrument_id ?? ""}`}>
                  <th scope="row">{h.symbol ?? "Unknown"}</th>
                  <td>{h.account_label ?? "—"}</td>
                  <td className="num">
                    {h.quantity !== null ? (
                      formatDecimal(h.quantity)
                    ) : (
                      <MissingValue reason="quantity_unverified" />
                    )}
                  </td>
                  <td className="num">
                    {h.price !== null ? (
                      `${formatDecimal(h.price, 2)} ${h.price_currency ?? h.native_currency}`
                    ) : (
                      <MissingValue reason={portfolioReason(h.quality_reason ?? "price_missing")} />
                    )}
                  </td>
                  <td>
                    {h.price_date ? (
                      <>
                        {h.price_date} ·{" "}
                        {h.price_source === "broker_snapshot"
                          ? "broker snapshot"
                          : (h.price_source ?? "unknown source")}
                        {h.price_age_days !== null && h.price_age_days > 0
                          ? ` (${h.price_age_days}d old)`
                          : ""}
                      </>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td>{fxText(h, c)}</td>
                  <td className="num">
                    <Amount
                      value={h.market_value}
                      currency={c}
                      reason={portfolioReason(h.quality_reason)}
                    />
                  </td>
                  <td>
                    <Badges labels={holdingBadges(h)} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
  }
  return (
    <section className="card card-wide" aria-labelledby="holdings-title">
      <h2 id="holdings-title">Holdings</h2>
      {body}
    </section>
  );
}

function fxText(h: Holding, reportCurrency: string): string {
  if (h.native_currency === reportCurrency) return "Same currency";
  if (!h.fx_rate_date) return "—";
  return `${h.fx_rate_date}${h.fx_source ? ` · ${h.fx_source}` : ""}`;
}

/** Broker cash per native currency, each account valued once. */
export function CashTable({
  report,
  isPending,
  error,
}: {
  report: HoldingsReport | undefined;
  isPending: boolean;
  error: unknown;
}) {
  let body;
  if (isPending) body = <Skeleton label="Loading cash" />;
  else if (error || !report)
    body = (
      <p role="alert" className="error">
        Cash could not be loaded: {errorText(error)}
      </p>
    );
  else {
    const rows = cashByCurrency(report.items);
    const c = report.report_currency;
    body =
      rows.length === 0 ? (
        <p className="muted">No broker cash accounts.</p>
      ) : (
        <div className="table-scroll">
          <table className="data-table" aria-label="Cash by currency">
            <thead>
              <tr>
                <th scope="col">Currency</th>
                <th scope="col" className="num">
                  Balance
                </th>
                <th scope="col" className="num">
                  Value ({c})
                </th>
                <th scope="col">FX date</th>
                <th scope="col">Accounts</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.currency}>
                  <th scope="row">{r.currency}</th>
                  <td className="num">
                    <Amount value={r.native} currency={r.currency} />
                  </td>
                  <td className="num">
                    <Amount value={r.value} currency={c} reason={portfolioReason("fx_missing")} />
                    {r.stale && (
                      <>
                        {" "}
                        <span className="badge badge-missing reason-badge">Stale FX rate</span>
                      </>
                    )}
                  </td>
                  <td>{r.currency === c ? "Same currency" : r.fxDates.join(", ") || "—"}</td>
                  <td>{r.accounts.join(", ")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
  }
  return (
    <section className="card card-wide" aria-labelledby="cash-title">
      <h2 id="cash-title">Cash by currency</h2>
      {body}
    </section>
  );
}
