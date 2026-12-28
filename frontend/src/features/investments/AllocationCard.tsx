import type { AsyncState } from "../../shared/asyncState";
import { QuerySection } from "../../shared/ui/QuerySection";
import { AXIS, CATEGORY_TICK, GRID_COLOR, HOVER_FILL, SERIES } from "../../shared/ui/chartTheme";
import { formatMoney, roundForDisplay } from "../../shared/format/money";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { formatPercent, toChartNumber } from "../../shared/format/money";
import { Amount, NotAvailable } from "../../shared/ui/values";
import type { Allocation, AllocationItem, PerformanceReport } from "./api";
import { methodLabel, portfolioReason, str } from "./format";
import { CoverageLabel } from "./parts";

/**
 * Allocation is a magnitude-per-holding job, so it is one hue with bars sorted by weight; identity is the axis label,
 * never color. Exact weights are in the table view.
 */
const ALLOCATION_COLOR = SERIES.petrol;

function itemLabel(i: AllocationItem): string {
  return i.kind === "cash" ? `Cash (${i.native_currency})` : (i.symbol ?? "Unknown");
}

function AllocTooltip({
  active,
  payload,
}: {
  active?: boolean;
  payload?: { payload?: { label: string; text: string } }[];
}) {
  const row = payload?.[0]?.payload;
  if (!active || !row) return null;
  return (
    <div className="chart-tooltip">
      <strong>{row.label}</strong>
      <p>{row.text}</p>
    </div>
  );
}

export function AllocationCard({ state }: { state: AsyncState<PerformanceReport> }) {
  return (
    <QuerySection
      title="Allocation"
      className="card card-alloc"
      state={state}
      loadingLabel="Loading allocation"
      loadingLines={4}
      errorPrefix="Allocation could not be loaded"
    >
      {({ allocation, report_currency }) => (
        <AllocationBody allocation={allocation} currency={report_currency} />
      )}
    </QuerySection>
  );
}

function AllocationBody({ allocation, currency }: { allocation: Allocation; currency: string }) {
  if (allocation.status !== "available")
    return (
      <>
        <p>
          <NotAvailable reason={allocation.reason} domain="portfolio" />
        </p>
        <Excluded allocation={allocation} />
      </>
    );
  const items = [...allocation.items].sort(
    (a, b) => (toChartNumber(b.weight) ?? 0) - (toChartNumber(a.weight) ?? 0),
  );
  const data = items.map((i) => ({
    label: itemLabel(i),
    weight: (toChartNumber(i.weight) ?? 0) * 100,
    text: `${formatPercent(roundForDisplay(i.weight, 4))} · ${formatMoney(roundForDisplay(i.market_value), currency)}`,
  }));
  return (
    <>
      <CoverageLabel status={allocation.coverage}>
        {allocation.coverage === "partial"
          ? "weights use known values only; unvalued lines are excluded"
          : ""}
      </CoverageLabel>
      <p className="muted">
        As of {allocation.as_of} · {methodLabel(allocation.method)} · denominator{" "}
        <Amount value={allocation.denominator} currency={currency} />
      </p>
      {items.length === 0 ? (
        <p className="muted">No valued positions or cash.</p>
      ) : (
        <figure className="trend-figure" aria-label="Allocation by holding">
          <div className="trend-chart">
            <ResponsiveContainer width="100%" height={Math.max(120, data.length * 32 + 40)}>
              <BarChart
                data={data}
                layout="vertical"
                margin={{ top: 4, right: 24, bottom: 4, left: 8 }}
              >
                <CartesianGrid stroke={GRID_COLOR} horizontal={false} />
                <XAxis type="number" domain={[0, 100]} unit="%" {...AXIS} />
                <YAxis type="category" dataKey="label" width={96} {...AXIS} tick={CATEGORY_TICK} />
                <Tooltip content={<AllocTooltip />} cursor={{ fill: HOVER_FILL }} />
                <Bar
                  dataKey="weight"
                  name="Weight"
                  fill={ALLOCATION_COLOR}
                  barSize={16}
                  radius={[0, 4, 4, 0]}
                  isAnimationActive={false}
                />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </figure>
      )}
      <details>
        <summary>Table view ({items.length} lines)</summary>
        <div className="table-scroll">
          <table className="data-table" aria-label="Allocation">
            <thead>
              <tr>
                <th scope="col">Holding</th>
                <th scope="col" className="num">
                  Market value
                </th>
                <th scope="col" className="num">
                  Weight
                </th>
              </tr>
            </thead>
            <tbody>
              {items.map((i) => (
                <tr key={`${i.kind}-${i.account_id}-${i.instrument_id ?? i.native_currency}`}>
                  <th scope="row">{itemLabel(i)}</th>
                  <td className="num">
                    <Amount value={i.market_value} currency={currency} />
                  </td>
                  <td className="num">{formatPercent(i.weight)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
      <dl className="counters counters-row">
        <dt>Securities</dt>
        <dd>
          {allocation.securities_weight !== null
            ? formatPercent(roundForDisplay(allocation.securities_weight, 4))
            : "—"}
        </dd>
        <dt>Cash</dt>
        <dd>
          {allocation.cash_weight !== null
            ? formatPercent(roundForDisplay(allocation.cash_weight, 4))
            : "—"}
        </dd>
      </dl>
      <Excluded allocation={allocation} />
    </>
  );
}

function Excluded({ allocation }: { allocation: Allocation }) {
  if (allocation.excluded.length === 0) return null;
  return (
    <div>
      <p className="muted">Excluded from the weights ({allocation.excluded.length}):</p>
      <ul aria-label="Excluded from allocation">
        {allocation.excluded.map((e, i) => (
          <li key={i}>
            {str(e.kind, "line")}: {portfolioReason(typeof e.reason === "string" ? e.reason : null)}
          </li>
        ))}
      </ul>
    </div>
  );
}
