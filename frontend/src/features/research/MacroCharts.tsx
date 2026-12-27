import {
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { ApiError } from "../../api/client";
import { MACRO_SERIES, useMacroSeries, type MacroObservations } from "./api";
import { errorText, SERIES_COLORS, toPoints, type Point } from "./format";

function SeriesChart({ id, data }: { id: (typeof MACRO_SERIES)[number]; data: MacroObservations }) {
  const points = toPoints(data);
  const color = SERIES_COLORS[id];
  const units = data.series.units ?? "units not reported";
  return (
    <figure className="macro-figure" aria-labelledby={`macro-${id}-title`}>
      <figcaption id={`macro-${id}-title`}>
        <strong>{data.series.title}</strong> ({id}) · {units}
        {data.series.frequency ? ` · ${data.series.frequency}` : ""}
      </figcaption>
      {points.length === 0 ? (
        <p>No observations stored yet.</p>
      ) : (
        <div className="macro-chart">
          <ResponsiveContainer width="100%" height={220}>
            <LineChart data={points} margin={{ top: 8, right: 16, bottom: 8, left: 8 }}>
              <CartesianGrid stroke="#e6e6e6" vertical={false} />
              <XAxis dataKey="date" tick={{ fill: "#666666", fontSize: 12 }} minTickGap={32} />
              <YAxis
                tick={{ fill: "#666666", fontSize: 12 }}
                width={56}
                domain={["auto", "auto"]}
              />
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
          if (!r || r.isPending) return <p key={id}>Loading {id}…</p>;
          if (r.isError) {
            const notSynced = r.error instanceof ApiError && r.error.status === 404;
            return (
              <p key={id} role={notSynced ? undefined : "alert"}>
                {id}: {notSynced ? "not synced yet (needs a FRED API key)." : errorText(r.error)}
              </p>
            );
          }
          return <SeriesChart key={id} id={id} data={r.data} />;
        })}
      </div>
    </section>
  );
}
