import { errorText } from "../../shared/errors";
import { useAccounts, useImportHistory } from "./api";
import { JobStatus, ReconciliationBadge, StageBadge } from "./badges";

function day(iso: string): string {
  return iso.slice(0, 10);
}

export function ImportHistory({ onOpen }: { onOpen: (id: string) => void }) {
  const history = useImportHistory();
  const accounts = useAccounts();
  const labels = new Map((accounts.data ?? []).map((a) => [a.id, a.label]));

  return (
    <section className="import-panel" aria-labelledby="history-heading">
      <h2 id="history-heading">Import history</h2>
      {history.isPending && <p className="muted">Loading imports…</p>}
      {history.isError && (
        <p role="alert" className="error">
          Could not load imports: {errorText(history.error)}
        </p>
      )}
      {history.isSuccess && history.data.length === 0 && (
        <p className="muted">No imports yet. Upload a statement to get started.</p>
      )}
      {history.isSuccess && history.data.length > 0 && (
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr>
                <th scope="col">Uploaded</th>
                <th scope="col">Account</th>
                <th scope="col" className="num">
                  Rows
                </th>
                <th scope="col">Status</th>
                <th scope="col">Reconciliation</th>
                <th scope="col">Job</th>
                <th scope="col">
                  <span className="visually-hidden">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {history.data.map((imp) => (
                <tr key={imp.id}>
                  <td>{day(imp.created_at)}</td>
                  <td>
                    {imp.account_id ? (labels.get(imp.account_id) ?? "Unknown account") : "—"}
                  </td>
                  <td className="num">{imp.counters.rows ?? "—"}</td>
                  <td>
                    <StageBadge status={imp.status} />
                  </td>
                  <td>
                    <ReconciliationBadge status={imp.reconciliation_status} />
                  </td>
                  <td>
                    <JobStatus job={imp.job} />
                  </td>
                  <td>
                    <button
                      type="button"
                      onClick={() => {
                        onOpen(imp.id);
                      }}
                    >
                      Open
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
