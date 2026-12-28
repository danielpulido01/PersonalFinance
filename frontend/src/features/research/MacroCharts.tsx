import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { AXIS, CHART_MARGIN, GRID_COLOR } from "../../shared/ui/chartTheme";
import { ApiError } from "../../api/client";
import { MACRO_SERIES, useMacroSeries, type MacroObservations } from "./api";
import { queryState } from "../../shared/asyncState";
import { QueryContent } from "../../shared/ui/QuerySection";
import { SERIES_COLORS, toPoints, type Point } from "./format";

function SeriesChart({ id, data }: { id: (typeof MACRO_SERIES)[number]; data: MacroObservations }) {
  const points = toPoints(data);
  const color = SERIES_COLORS[id];
  const units = data.series.units ?? "units not reported";
  return (
    <figure className="macro-figure" aria-labelledby={`macro-${id}-title`}>
      <figcaption id={`macro-${id}-title`}>
        <strong>{data.series.title}</strong>
        <span className="muted">
          {id}, {units}
          {data.series.frequency ? `, ${data.series.frequency}` : ""}
        </span>
      </figcaption>
      {points.length === 0 ? (
        <p>No observations stored yet.</p>
      ) : (
        <div className="macro-chart">
          <ResponsiveContainer width="100%" height={220}>
            <LineChart data={points} margin={CHART_MARGIN}>
              <CartesianGrid stroke={GRID_COLOR} vertical={false} />
              <XAxis dataKey="date" {...AXIS} minTickGap={32} />
              <YAxis {...AXIS} width={56} domain={["auto", "auto"]} />
              <Tooltip
                formatter={(_value, _name, item) => {
                  const raw = (item.payload as Point | undefined)?.raw;
                  return [raw ?? "Missing", id];
                }}
              />
              <Line
                type="linear"
                dataKey="value"
                name={id}
                stroke={color}
                strokeWidth={2}
                dot={false}
                activeDot={{ r: 4 }}
                connectNulls={false}
                isAnimationActive={false}
              />
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
      {data.missing_count > 0 && (
        <p className="muted">
          {data.missing_count} missing observation(s) are shown as gaps, not zero.
        </p>
      )}
      <details>
        <summary>Table view ({points.length} observations)</summary>
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Value ({units})</th>
              </tr>
            </thead>
            <tbody>
              {points.map((p) => (
                <tr key={p.date}>
                  <td>{p.date}</td>
                  <td>{p.raw ?? <span className="badge badge-missing">Missing</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}

export function MacroCharts() {
  const results = useMacroSeries();
  return (
    <section aria-labelledby="macro-title" className="research-panel">
      <h2 id="macro-title">Macro series (FRED)</h2>
      <p className="muted">
        Latest stored values. Descriptive public macro data, not a market prediction.
      </p>
      <div className="macro-grid">
        {MACRO_SERIES.map((id, i) => {
          const r = results[i];
          if (!r) return null;
          if (r.error instanceof ApiError && r.error.status === 404) {
            return <p key={id}>{id}: not synced yet (needs a FRED API key).</p>;
          }
          return (
            <div key={id} className="macro-series">
              <QueryContent state={queryState(r)} loading={<p>Loading {id}…</p>} errorPrefix={id}>
                {(data) => <SeriesChart id={id} data={data} />}
              </QueryContent>
            </div>
          );
        })}
      </div>
    </section>
  );
}
