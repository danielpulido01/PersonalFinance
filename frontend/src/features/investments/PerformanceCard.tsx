import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  AXIS,
  CHART_MARGIN,
  GRID_COLOR,
  SERIES,
  ZERO_LINE_COLOR,
} from "../../shared/ui/chartTheme";
import { errorText } from "../../shared/errors";
import { formatPercent } from "../../shared/format/money";
import { Amount } from "../../shared/ui/values";
import { Skeleton } from "../../shared/ui/Skeleton";
import type { PerformanceReport } from "./api";
import { growthPoints, methodLabel, portfolioReason, type GrowthPoint } from "./format";
import { CoverageLabel, MetricValue, NotAvailable } from "./parts";

/** Single series, so one hue and no legend; the title names it. */
const PERFORMANCE_COLOR = SERIES.petrol;

function ValuePoint({
  point,
  currency,
}: {
  point: PerformanceReport["start_value"];
  currency: string;
}) {
  if (point.value !== null) return <Amount value={point.value} currency={currency} />;
  return (
    <>
      <NotAvailable reason={point.reason} />{" "}
      <span className="muted">
        (known <Amount value={point.known_value} currency={currency} />)
      </span>
    </>
  );
}

/** Net external flows versus gain over (start, end]: what owners put in vs what the portfolio earned. */
export function FlowsGainCard({
  report,
  isPending,
  error,
}: {
  report: PerformanceReport | undefined;
  isPending: boolean;
  error: unknown;
}) {
  let body;
  if (isPending) body = <Skeleton label="Loading flows and gain" lines={5} />;
  else if (error || !report)
    body = (
      <p role="alert" className="error">
        Flows and gain could not be loaded: {errorText(error)}
      </p>
    );
  else {
    const c = report.report_currency;
    const f = report.flows;
    body = (
      <>
        <CoverageLabel status={report.status}>
          {f.unknown > 0 ? `${f.unknown} of ${f.count} external flows have no known amount` : ""}
        </CoverageLabel>
        <div className="table-scroll">
          <table className="data-table statement" aria-label="Net flows versus gain">
            <tbody>
              <tr>
                <th scope="row">Start value ({report.start})</th>
                <td className="num">
                  <ValuePoint point={report.start_value} currency={c} />
                </td>
              </tr>
              <tr>
                <th scope="row">Contributions</th>
                <td className="num">
                  <Amount
                    value={f.contributions}
                    currency={c}
                    reason={portfolioReason("external_flow_unknown")}
                  />
                </td>
              </tr>
              <tr>
                <th scope="row">Withdrawals</th>
                <td className="num">
                  <Amount
                    value={f.withdrawals}
                    currency={c}
                    reason={portfolioReason("external_flow_unknown")}
                  />
                </td>
              </tr>
              <tr>
                <th scope="row">Net external flows</th>
                <td className="num">
                  <Amount
                    value={f.net_external_flows}
                    currency={c}
                    reason={portfolioReason("external_flow_unknown")}
                  />
                </td>
              </tr>
              <tr>
                <th scope="row">End value ({report.end})</th>
                <td className="num">
                  <ValuePoint point={report.end_value} currency={c} />
                </td>
              </tr>
              <tr>
                <th scope="row">Absolute gain</th>
                <td className="num">
                  <MetricValue metric={report.absolute_gain} kind="money" currency={c} />
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p className="muted">
          Gain = {methodLabel(report.absolute_gain.method)}. It includes price changes, income kept
          in the portfolio, fees and currency effects; dividends and reinvestment are internal, not
          flows.
        </p>
      </>
    );
  }
  return (
    <section className="card card-flows" aria-labelledby="flows-title">
      <h2 id="flows-title">Net flows vs gain</h2>
      {body}
    </section>
  );
}

function GrowthTooltip({
  active,
  payload,
}: {
  active?: boolean;
  payload?: { payload?: GrowthPoint }[];
}) {
  const p = payload?.[0]?.payload;
  if (!active || !p) return null;
  return (
    <div className="chart-tooltip">
      <strong>{p.date}</strong>
      <p>Cumulative TWR: {p.cumulative.toFixed(2)}%</p>
    </div>
  );
}

/**
 * Returns: exact TWR when coverage supports it (with a cumulative chart over its sub-periods);
 * otherwise TWR is N/A with the reason and Modified Dietz is shown as a labeled approximation,
 * with no chart, since there is no valid covered path to draw.
 */
export function PerformanceCard({
  report,
  isPending,
  error,
}: {
  report: PerformanceReport | undefined;
  isPending: boolean;
  error: unknown;
}) {
  let body;
  if (isPending) body = <Skeleton label="Loading performance" lines={6} />;
  else if (error || !report)
    body = (
      <p role="alert" className="error">
        Performance could not be loaded: {errorText(error)}
      </p>
    );
  else {
    const { twr, modified_dietz: md } = report;
    const points = growthPoints(twr);
    body = (
      <>
        <p className="muted">
          {report.start} to {report.end} in {report.report_currency} · flows counted at end of day
        </p>
        <dl className="counters counters-row">
          <dt>
            Time-weighted return <span className="badge">Method: TWR</span>
          </dt>
          <dd data-testid="twr-value">
            <MetricValue metric={twr} kind="ratio" />
          </dd>
          <dt>
            Modified Dietz <span className="badge badge-partial">Approximation</span>
          </dt>
          <dd data-testid="dietz-value">
            <MetricValue metric={md} kind="ratio" />
          </dd>
        </dl>
        {twr.status !== "available" && twr.missing_dates.length > 0 && (
          <p className="muted">Missing complete valuations on: {twr.missing_dates.join(", ")}</p>
        )}
        <p className="muted">{md.disclosure}</p>
        {points ? (
          <figure className="trend-figure" aria-label="Cumulative time-weighted return">
            <figcaption className="muted">
              Cumulative return · {methodLabel(twr.method)} · covered period {points[0]?.date} to{" "}
              {points.at(-1)?.date}
            </figcaption>
            <div className="trend-chart">
              <ResponsiveContainer width="100%" height={240}>
                <LineChart data={points} margin={CHART_MARGIN}>
                  <CartesianGrid stroke={GRID_COLOR} vertical={false} />
                  <XAxis dataKey="date" {...AXIS} minTickGap={24} />
                  <YAxis unit="%" {...AXIS} width={64} />
                  <ReferenceLine y={0} stroke={ZERO_LINE_COLOR} />
                  <Tooltip content={<GrowthTooltip />} />
                  <Line
                    type="linear"
                    dataKey="cumulative"
                    name="Cumulative TWR"
                    stroke={PERFORMANCE_COLOR}
                    strokeWidth={2}
                    dot={{ r: 3 }}
                    activeDot={{ r: 5 }}
                    isAnimationActive={false}
                  />
                </LineChart>
              </ResponsiveContainer>
            </div>
            <details>
              <summary>Table view ({twr.subperiods.length} sub-periods)</summary>
              <div className="table-scroll">
                <table className="data-table" aria-label="TWR sub-periods">
                  <thead>
                    <tr>
                      <th scope="col">From</th>
                      <th scope="col">To</th>
                      <th scope="col" className="num">
                        Start value
                      </th>
                      <th scope="col" className="num">
                        End value
                      </th>
                      <th scope="col" className="num">
                        Flow at end
                      </th>
                      <th scope="col" className="num">
                        Return
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {twr.subperiods.map((s) => (
                      <tr key={`${s.start}-${s.end}`}>
                        <td>{s.start}</td>
                        <td>{s.end}</td>
                        <td className="num">
                          <Amount value={s.start_value} currency={report.report_currency} />
                        </td>
                        <td className="num">
                          <Amount value={s.end_value} currency={report.report_currency} />
                        </td>
                        <td className="num">
                          <Amount value={s.flow_at_end} currency={report.report_currency} />
                        </td>
                        <td className="num">
                          {s.period_return !== null ? formatPercent(s.period_return) : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </details>
          </figure>
        ) : (
          <p className="muted" role="note">
            No performance chart: exact TWR is not available for this period
            {twr.reason ? ` (${portfolioReason(twr.reason)})` : ""}. Charts are drawn only for fully
            covered periods.
          </p>
        )}
      </>
    );
  }
  return (
    <section className="card card-perf" aria-labelledby="perf-title">
      <h2 id="perf-title">Performance</h2>
      {report && !isPending && !error ? <CoverageLabel status={report.status} /> : null}
      {body}
    </section>
  );
}
