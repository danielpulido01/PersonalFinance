import { Icon } from "../../components/Icon";
import type { DataQualityAlert } from "./alerts";

const SEVERITY_LABEL = { critical: "Action needed", warning: "Warning" } as const;

export function DataQualityAlerts({
  alerts,
  loading,
  reconciliationFailed,
}: {
  alerts: DataQualityAlert[];
  loading: boolean;
  reconciliationFailed: boolean;
}) {
  return (
    <section className="card card-side" aria-labelledby="dq-title">
      <h2 id="dq-title">Data quality</h2>
      {alerts.length === 0 && !loading && (
        <p className="success">No data-quality issues found in the loaded reports.</p>
      )}
      {loading && alerts.length === 0 && <p className="muted">Checking data quality…</p>}
      {reconciliationFailed && (
        <p className="warning">Account reconciliation status could not be loaded.</p>
      )}
      <ul className="alerts">
        {alerts.map((a) => (
          <li key={a.id} className={`alert alert-${a.severity}`} data-alert={a.id}>
            <p className="alert-title">
              <Icon name={a.severity} />
              <span>
                <span className="visually-hidden">{SEVERITY_LABEL[a.severity]}: </span>
                {a.title}
              </span>
            </p>
            {a.details.length > 0 && (
              <ul>
                {a.details.map((d) => (
                  <li key={d}>{d}</li>
                ))}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
