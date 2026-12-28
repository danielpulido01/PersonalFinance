import { AXIS, CATEGORY_TICK, GRID_COLOR, HOVER_FILL, SERIES } from "../../shared/ui/chartTheme";
import { formatMoney, roundForDisplay } from "../../shared/format/money";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { errorText } from "../../shared/errors";
import { formatPercent, toChartNumber } from "../../shared/format/money";
import { Amount } from "../../shared/ui/values";
import { Skeleton } from "../../shared/ui/Skeleton";
import type { Allocation, AllocationItem } from "./api";
import { methodLabel, portfolioReason, str } from "./format";
import { CoverageLabel, NotAvailable } from "./parts";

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

export function AllocationCard({
  allocation,
  currency,
  isPending,
  error,
}: {
  allocation: Allocation | undefined;
  currency: string | undefined;
  isPending: boolean;
  error: unknown;
}) {
  let body;
  if (isPending) body = <Skeleton label="Loading allocation" lines={4} />;
  else if (error || !allocation)
    body = (
      <p role="alert" className="error">
        Allocation could not be loaded: {errorText(error)}
      </p>
    );
  else if (allocation.status !== "available")
    body = (
      <>
        <p>
          <NotAvailable reason={allocation.reason} />
        </p>
        <Excluded allocation={allocation} />
      </>
    );
  else {
    const items = [...allocation.items].sort(
      (a, b) => (toChartNumber(b.weight) ?? 0) - (toChartNumber(a.weight) ?? 0),
    );
    const data = items.map((i) => ({
      label: itemLabel(i),
      weight: (toChartNumber(i.weight) ?? 0) * 100,
      text: `${formatPercent(roundForDisplay(i.weight, 4))} · ${formatMoney(roundForDisplay(i.market_value), currency)}`,
    }));
    body = (
      <>
        <CoverageLabel status={allocation.coverage}>
          {allocation.coverage === "partial"
            ? "weights use known values only; unvalued lines are excluded"
            : ""}
        </CoverageLabel>
        <p className="muted">
          As of {allocation.as_of} · {methodLabel(allocation.method)} · denominator{" "}
          <Amount value={allocation.denominator} currency={currency ?? null} />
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
                  <YAxis
                    type="category"
                    dataKey="label"
                    width={96}
                    {...AXIS}
                    tick={CATEGORY_TICK}
                  />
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
                      <Amount value={i.market_value} currency={currency ?? null} />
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
  return (
    <section className="card card-alloc" aria-labelledby="alloc-title">
      <h2 id="alloc-title">Allocation</h2>
      {body}
    </section>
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
