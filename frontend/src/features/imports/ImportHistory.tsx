import { queryState } from "../../shared/asyncState";
import { Instant } from "../../shared/ui/Instant";
import { QueryContent } from "../../shared/ui/QuerySection";
import { ReconciliationBadge } from "../../shared/ui/values";
import { useAccounts, useImportHistory } from "./api";
import { JobStatus, StageBadge } from "./badges";

export function ImportHistory({ onOpen }: { onOpen: (id: string) => void }) {
  const history = useImportHistory();
  const accounts = useAccounts();
  const labels = new Map((accounts.data ?? []).map((a) => [a.id, a.label]));

  return (
    <section className="import-panel" aria-labelledby="history-heading">
      <h2 id="history-heading">Import history</h2>
      <QueryContent
        state={queryState(history)}
        loading={<p className="muted">Loading imports…</p>}
        errorPrefix="Could not load imports"
      >
        {(imports) =>
          imports.length === 0 ? (
            <p className="muted">No imports yet. Upload a statement to get started.</p>
          ) : (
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
                  {imports.map((imp) => (
                    <tr key={imp.id}>
                      <td>
                        <Instant value={imp.created_at} dateOnly />
                      </td>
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
          )
        }
      </QueryContent>
    </section>
  );
}
