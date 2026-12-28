import type { AsyncState } from "../../shared/asyncState";
import { QuerySection } from "../../shared/ui/QuerySection";
import { formatDecimal } from "../../shared/format/money";
import { Amount, NotAvailable } from "../../shared/ui/values";
import type { PerformanceReport } from "./api";
import { methodLabel } from "./format";
import { MetricValue } from "./parts";

/** Economic FIFO realized/unrealized P&L; each unknown line shows N/A with its reason. */
export function PnlCard({
  state,
  symbols,
}: {
  state: AsyncState<PerformanceReport>;
  /** instrument_id -> symbol, from holdings, to name disposals. */
  symbols: ReadonlyMap<string, string>;
}) {
  return (
    <QuerySection
      title="Realized and unrealized P&L"
      className="card card-wide"
      state={state}
      loadingLabel="Loading profit and loss"
      loadingLines={4}
      errorPrefix="Profit and loss could not be loaded"
    >
      {(report) => <PnlBody report={report} symbols={symbols} />}
    </QuerySection>
  );
}

function PnlBody({
  report,
  symbols,
}: {
  report: PerformanceReport;
  symbols: ReadonlyMap<string, string>;
}) {
  const c = report.report_currency;
  const { realized, unrealized, disclosure } = report.pnl;
  return (
    <>
      <p className="muted">
        {methodLabel(realized.method)}. {disclosure}
      </p>
      <dl className="counters counters-row">
        <dt>
          Realized ({report.start} to {report.end})
        </dt>
        <dd data-testid="realized-value">
          <MetricValue metric={realized} kind="money" currency={c} />
          {realized.status !== "available" && realized.disposals_known > 0 && (
            <span className="muted">
              {" "}
              known part <Amount value={realized.known_value} currency={c} /> (
              {realized.disposals_known} of {realized.disposals_total} disposals)
            </span>
          )}
        </dd>
        <dt>Unrealized (as of {report.end})</dt>
        <dd data-testid="unrealized-value">
          <MetricValue metric={unrealized} kind="money" currency={c} />
          {unrealized.status !== "available" && (
            <span className="muted">
              {" "}
              known part <Amount value={unrealized.known_value} currency={c} />
            </span>
          )}
        </dd>
      </dl>
      {unrealized.items.length > 0 && (
        <div className="table-scroll">
          <table className="data-table" aria-label="Unrealized by position">
            <thead>
              <tr>
                <th scope="col">Symbol</th>
                <th scope="col" className="num">
                  Quantity
                </th>
                <th scope="col" className="num">
                  Basis
                </th>
                <th scope="col" className="num">
                  Market value
                </th>
                <th scope="col" className="num">
                  Unrealized
                </th>
              </tr>
            </thead>
            <tbody>
              {unrealized.items.map((i) => (
                <tr key={`${i.account_id}-${i.instrument_id}`}>
                  <th scope="row">{i.symbol ?? symbols.get(i.instrument_id) ?? "Unknown"}</th>
                  <td className="num">{i.quantity !== null ? formatDecimal(i.quantity) : "—"}</td>
                  <td className="num">
                    {i.basis !== null ? (
                      <Amount value={i.basis} currency={c} />
                    ) : (
                      <NotAvailable reason={i.reason} domain="portfolio" />
                    )}
                  </td>
                  <td className="num">
                    <Amount
                      value={i.market_value}
                      currency={c}
                      reason="market_value_missing"
                      domain="portfolio"
                    />
                  </td>
                  <td className="num">
                    {i.unrealized !== null ? (
                      <Amount value={i.unrealized} currency={c} />
                    ) : (
                      <NotAvailable reason={i.reason} domain="portfolio" />
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {realized.items.length > 0 ? (
        <div className="table-scroll">
          <table className="data-table" aria-label="Realized disposals">
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Symbol</th>
                <th scope="col" className="num">
                  Quantity
                </th>
                <th scope="col" className="num">
                  Net proceeds
                </th>
                <th scope="col" className="num">
                  Allocated cost
                </th>
                <th scope="col" className="num">
                  Realized
                </th>
              </tr>
            </thead>
            <tbody>
              {realized.items.map((d) => (
                <tr key={d.trade_id}>
                  <td>{d.trade_date}</td>
                  <td>{symbols.get(d.instrument_id) ?? "Unknown"}</td>
                  <td className="num">{formatDecimal(d.quantity)}</td>
                  <td className="num">
                    {d.net_proceeds !== null ? (
                      <Amount value={d.net_proceeds} currency={c} />
                    ) : (
                      <NotAvailable reason={d.reason} domain="portfolio" />
                    )}
                  </td>
                  <td className="num">
                    {d.allocated_cost !== null ? (
                      <Amount value={d.allocated_cost} currency={c} />
                    ) : (
                      <NotAvailable reason={d.reason} domain="portfolio" />
                    )}
                  </td>
                  <td className="num">
                    {d.realized !== null ? (
                      <Amount value={d.realized} currency={c} />
                    ) : (
                      <NotAvailable reason={d.reason} domain="portfolio" />
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="muted">No disposals in this period.</p>
      )}
    </>
  );
}
