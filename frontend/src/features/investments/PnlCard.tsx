import { formatDecimal } from "../../shared/format/money";
import { errorText } from "../../shared/errors";
import { Amount } from "../../shared/ui/values";
import { Skeleton } from "../../shared/ui/Skeleton";
import type { PerformanceReport } from "./api";
import { methodLabel, portfolioReason } from "./format";
import { MetricValue, NotAvailable } from "./parts";

/** Economic FIFO realized/unrealized P&L; each unknown line shows N/A with its reason. */
export function PnlCard({
  report,
  symbols,
  isPending,
  error,
}: {
  report: PerformanceReport | undefined;
  /** instrument_id -> symbol, from holdings, to name disposals. */
  symbols: ReadonlyMap<string, string>;
  isPending: boolean;
  error: unknown;
}) {
  let body;
  if (isPending) body = <Skeleton label="Loading profit and loss" lines={4} />;
  else if (error || !report)
    body = (
      <p role="alert" className="error">
        Profit and loss could not be loaded: {errorText(error)}
      </p>
    );
  else {
    const c = report.report_currency;
    const { realized, unrealized, disclosure } = report.pnl;
    body = (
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
                        <NotAvailable reason={i.reason} />
                      )}
                    </td>
                    <td className="num">
                      <Amount
                        value={i.market_value}
                        currency={c}
                        reason={portfolioReason("market_value_missing")}
                      />
                    </td>
                    <td className="num">
                      {i.unrealized !== null ? (
                        <Amount value={i.unrealized} currency={c} />
                      ) : (
                        <NotAvailable reason={i.reason} />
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
                        <NotAvailable reason={d.reason} />
                      )}
                    </td>
                    <td className="num">
                      {d.allocated_cost !== null ? (
                        <Amount value={d.allocated_cost} currency={c} />
                      ) : (
                        <NotAvailable reason={d.reason} />
                      )}
                    </td>
                    <td className="num">
                      {d.realized !== null ? (
                        <Amount value={d.realized} currency={c} />
                      ) : (
                        <NotAvailable reason={d.reason} />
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
  return (
    <section className="card card-wide" aria-labelledby="pnl-title">
      <h2 id="pnl-title">Realized and unrealized P&amp;L</h2>
      {body}
    </section>
  );
}
