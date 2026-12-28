import type { ReactNode } from "react";
import {
  CartesianGrid,
  Legend,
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
  ZERO_LINE_COLOR,
  formatTick,
} from "../../shared/ui/chartTheme";
import { formatMoney, roundForDisplay } from "../../shared/format/money";
import type { CashFlowReport, Total } from "./api";
import { TREND_SERIES, trendRows, type TrendRow } from "./trend";
import { errorText } from "../../shared/errors";
import { formatPercent } from "../../shared/format/money";
import { MissingValue, ReasonBadge } from "../../shared/ui/values";
import { Skeleton } from "../../shared/ui/Skeleton";
import { TotalValue } from "./parts";

function TrendTooltip({
  active,
  label,
  rows,
  currency,
}: {
  active?: boolean;
  label?: string | number;
  rows: TrendRow[];
  currency: string;
}) {
  if (!active || label === undefined) return null;
  const row = rows.find((r) => r.month === label);
  if (!row) return null;
  return (
    <div className="chart-tooltip">
      <strong>{row.month}</strong>
      {!row.hasData ? (
        <p>No postings recorded</p>
      ) : (
        <ul>
          {TREND_SERIES.map((s) => {
            const t = row.totals[s.key];
            return (
              <li key={s.key}>
                <span className="swatch" style={{ background: s.color }} /> {s.label}:{" "}
                {t?.value != null ? formatMoney(roundForDisplay(t.value), currency) : "—"}
                {t && t.status !== "complete" ? ` (${t.status})` : ""}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

export interface DateRange {
  start: string;
  end: string;
}

export function CashFlowTrend({
  report,
  isPending,
  error,
  range,
  onRangeChange,
  presets,
}: {
  report: CashFlowReport | undefined;
  isPending: boolean;
  error: unknown;
  range: DateRange;
  onRangeChange: (next: DateRange) => void;
  presets: { label: string; range: DateRange }[];
}) {
  const invalid = range.start > range.end;
  let body: ReactNode;
  if (invalid) {
    body = (
      <p role="alert" className="error">
        The start date must not be after the end date.
      </p>
    );
  } else if (isPending) {
    body = <Skeleton label="Loading cash flow" lines={6} />;
  } else if (error || !report) {
    body = (
      <p role="alert" className="error">
        Cash flow could not be loaded: {errorText(error)}
      </p>
    );
  } else if (report.items.length === 0) {
    body = <p className="muted">No income or spending recorded between these dates.</p>;
  } else {
    body = <TrendBody report={report} />;
  }
  return (
    <section className="card card-main" aria-labelledby="cf-title">
      <h2 id="cf-title">Monthly cash flow</h2>
      <form
        className="inline-form range-filter"
        onSubmit={(e) => {
          e.preventDefault();
        }}
      >
        <label>
          From{" "}
          <input
            type="date"
            value={range.start}
            onChange={(e) => {
              if (e.target.value) onRangeChange({ ...range, start: e.target.value });
            }}
          />
        </label>
        <label>
          To{" "}
          <input
            type="date"
            value={range.end}
            onChange={(e) => {
              if (e.target.value) onRangeChange({ ...range, end: e.target.value });
            }}
          />
        </label>
        <div role="group" aria-label="Range presets" className="presets">
          {presets.map((p) => (
            <button
              key={p.label}
              type="button"
              aria-pressed={p.range.start === range.start && p.range.end === range.end}
              onClick={() => {
                onRangeChange(p.range);
              }}
            >
              {p.label}
            </button>
          ))}
        </div>
      </form>
      {body}
    </section>
  );
}

function TrendBody({ report }: { report: CashFlowReport }) {
  const rows = trendRows(report);
  const currency = report.report_currency;
  const data = rows.map((r) => ({ month: r.month, ...r.plot }));
  const gaps = rows.filter((r) => !r.hasData).length;
  const unknown = rows.some((r) => TREND_SERIES.some((s) => r.hasData && r.plot[s.key] === null));
  return (
    <>
      <p className="muted">
        {report.start} to {report.end} in {currency}
        {report.status === "partial" && (
          <>
            {" "}
            <span className="badge badge-partial">Partial</span> some flows lack an FX rate or are
            unreconciled
          </>
        )}
      </p>
      <figure className="trend-figure" aria-label="Monthly cash flow trend">
        <div className="trend-chart">
          <ResponsiveContainer width="100%" height={390}>
            <LineChart data={data} margin={CHART_MARGIN}>
              <CartesianGrid stroke={GRID_COLOR} vertical={false} />
              <XAxis dataKey="month" {...AXIS} padding={{ left: 12, right: 12 }} minTickGap={24} />
              <YAxis {...AXIS} tickFormatter={formatTick} width={52} />
              <ReferenceLine y={0} stroke={ZERO_LINE_COLOR} />
              <Tooltip content={<TrendTooltip rows={rows} currency={currency} />} />
              <Legend
                itemSorter={null}
                formatter={(name: string) => <span className="legend-label">{name}</span>}
              />
              {TREND_SERIES.map((s) => (
                <Line
                  key={s.key}
                  type="linear"
                  dataKey={s.key}
                  name={s.label}
                  stroke={s.color}
                  strokeWidth={2}
                  dot={{ r: 3 }}
                  activeDot={{ r: 5 }}
                  connectNulls={false}
                  isAnimationActive={false}
                />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
        {(gaps > 0 || unknown) && (
          <figcaption className="muted">
            Months without postings or with unknown totals are gaps, not zero.
          </figcaption>
        )}
      </figure>
      <details>
        <summary>Table view ({rows.length} months)</summary>
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr>
                <th scope="col">Month</th>
                {TREND_SERIES.map((s) => (
                  <th scope="col" key={s.key} className="num">
                    {s.label}
                  </th>
                ))}
                <th scope="col" className="num">
                  Savings rate
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.month}>
                  <th scope="row">{r.month}</th>
                  {r.hasData ? (
                    <>
                      {TREND_SERIES.map((s) => (
                        <td key={s.key} className="num">
                          <TotalValue total={r.totals[s.key]} currency={currency} />
                        </td>
                      ))}
                      <td className="num">
                        <RateValue total={r.totals.savings_rate} />
                      </td>
                    </>
                  ) : (
                    <td colSpan={TREND_SERIES.length + 1}>
                      <MissingValue reason="no_postings" />
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </>
  );
}

/** A savings-rate total: percent, "N/A" (income zero/negative) or "—" (unknown). */
export function RateValue({ total }: { total: Total | undefined }) {
  if (!total) return <MissingValue reason="input_unknown" />;
  if (total.status === "not_applicable") {
    return (
      <span className="missing-value">
        N/A <ReasonBadge reason={total.reason ?? "not_applicable"} />
      </span>
    );
  }
  if (total.value === null) return <MissingValue reason={total.reason} />;
  return (
    <>
      <span className="amount" title={`Exact: ${formatPercent(total.value)}`}>
        {formatPercent(roundForDisplay(total.value, 4))}
      </span>
      {total.status === "partial" && (
        <>
          {" "}
          <span className="badge badge-partial">Partial</span>
        </>
      )}
    </>
  );
}

export function SavingsRateCard({
  report,
  isPending,
  error,
}: {
  report: CashFlowReport | undefined;
  isPending: boolean;
  error: unknown;
}) {
  return (
    <section className="card card-side" aria-labelledby="sr-title">
      <h2 id="sr-title">Savings rate</h2>
      {isPending ? (
        <Skeleton label="Loading savings rate" />
      ) : error || !report ? (
        <p role="alert" className="error">
          Savings rate could not be loaded: {errorText(error)}
        </p>
      ) : (
        <>
          <p className="headline-value">
            <RateValue total={report.totals.savings_rate} />
          </p>
          <p className="muted">
            {report.start} to {report.end} · savings ÷ eligible income
          </p>
          <dl className="counters">
            <dt>Eligible income</dt>
            <dd>
              <TotalValue total={report.totals.eligible_income} currency={report.report_currency} />
            </dd>
            <dt>Consumption</dt>
            <dd>
              <TotalValue total={report.totals.consumption} currency={report.report_currency} />
            </dd>
            <dt>Fees</dt>
            <dd>
              <TotalValue total={report.totals.fees} currency={report.report_currency} />
            </dd>
            <dt>Taxes</dt>
            <dd>
              <TotalValue total={report.totals.taxes} currency={report.report_currency} />
            </dd>
            <dt>Savings</dt>
            <dd>
              <TotalValue
                total={report.totals.household_savings}
                currency={report.report_currency}
              />
            </dd>
          </dl>
        </>
      )}
    </section>
  );
}
