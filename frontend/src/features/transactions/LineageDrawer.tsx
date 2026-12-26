import { errorText } from "../research/format";
import { useLineage, type CategoryRead } from "./api";

interface Props {
  eventId: string;
  categories: Map<string, CategoryRead>;
  onClose: () => void;
}

/** Source lineage of one transaction: import batch, staged row, entries and feedback. */
export function LineageDrawer({ eventId, categories, onClose }: Props) {
  const lineage = useLineage(eventId);
  const name = (id: string | null | undefined) =>
    id ? (categories.get(id)?.path ?? "Unknown category") : "—";
  return (
    <aside className="drawer" role="dialog" aria-label="Source lineage">
      <header className="drawer-header">
        <h2>Source lineage</h2>
        <button type="button" onClick={onClose}>
          Close
        </button>
      </header>
      {lineage.isPending && <p>Loading lineage…</p>}
      {lineage.isError && <p role="alert">{errorText(lineage.error)}</p>}
      {lineage.data && (
        <>
          <dl className="lineage-list">
            <dt>Account</dt>
            <dd>{lineage.data.account_label}</dd>
            <dt>Source</dt>
            <dd>
              {lineage.data.source_namespace}
              {lineage.data.source_type ? ` (${lineage.data.source_type})` : ""}
            </dd>
            <dt>Import batch</dt>
            <dd>
              {lineage.data.import_batch_id ?? "—"}
              {lineage.data.import_status ? ` · ${lineage.data.import_status}` : ""}
            </dd>
            <dt>File row</dt>
            <dd>
              {lineage.data.row_number ?? "—"}
              {lineage.data.staged_row_status ? ` · ${lineage.data.staged_row_status}` : ""}
            </dd>
            <dt>Source event</dt>
            <dd>
              {lineage.data.event_id} (occurrence {lineage.data.occurrence})
            </dd>
          </dl>
          <h3>Journal entries</h3>
          <ul>
            {lineage.data.entries.map((e) => (
              <li key={e.entry_id}>
                {e.effective_date} · {e.type} · {e.status}
                {e.active ? " · active" : ""}
                {e.reversal_of ? ` · reverses ${e.reversal_of}` : ""}
              </li>
            ))}
          </ul>
          <h3>Category feedback</h3>
          {lineage.data.feedback.length === 0 ? (
            <p className="muted">No confirmed category yet.</p>
          ) : (
            <ul>
              {lineage.data.feedback.map((f) => (
                <li key={f.id}>
                  {f.method}: {name(f.user_category)}
                  {f.proposed_category ? ` (suggested ${name(f.proposed_category)})` : ""}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </aside>
  );
}
