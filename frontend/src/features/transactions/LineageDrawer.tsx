import { useLayoutEffect, useRef } from "react";
import { Icon } from "../../shared/ui/Icon";
import { queryState } from "../../shared/asyncState";
import { QueryContent } from "../../shared/ui/QuerySection";
import { useLineage, type CategoryRead } from "./api";

interface Props {
  eventId: string;
  categories: Map<string, CategoryRead>;
  onClose: () => void;
}

/** Source lineage of one transaction: import batch, staged row, entries and feedback. */
export function LineageDrawer({ eventId, categories, onClose }: Props) {
  const lineage = useLineage(eventId);
  const ref = useRef<HTMLDialogElement>(null);
  // showModal traps focus and makes the page inert; close() hands focus back to the opener.
  useLayoutEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => {
      dialog?.close();
    };
  }, []);
  const name = (id: string | null | undefined) =>
    id ? (categories.get(id)?.path ?? "Unknown category") : "—";
  return (
    <dialog
      ref={ref}
      className="drawer"
      aria-label="Source lineage"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <header className="drawer-header">
        <h2>Source lineage</h2>
        <button type="button" className="btn-quiet" onClick={onClose}>
          <Icon name="close" />
          Close
        </button>
      </header>
      <QueryContent state={queryState(lineage)} loading={<p>Loading lineage…</p>}>
        {(source) => (
          <>
            <dl className="lineage-list">
              <dt>Account</dt>
              <dd>{source.account_label}</dd>
              <dt>Source</dt>
              <dd>
                {source.source_namespace}
                {source.source_type ? ` (${source.source_type})` : ""}
              </dd>
              <dt>Import batch</dt>
              <dd>
                {source.import_batch_id ?? "—"}
                {source.import_status ? ` · ${source.import_status}` : ""}
              </dd>
              <dt>File row</dt>
              <dd>
                {source.row_number ?? "—"}
                {source.staged_row_status ? ` · ${source.staged_row_status}` : ""}
              </dd>
              <dt>Source event</dt>
              <dd>
                {source.event_id} (occurrence {source.occurrence})
              </dd>
            </dl>
            <h3>Journal entries</h3>
            <ul>
              {source.entries.map((e) => (
                <li key={e.entry_id}>
                  {e.effective_date} · {e.type} · {e.status}
                  {e.active ? " · active" : ""}
                  {e.reversal_of ? ` · reverses ${e.reversal_of}` : ""}
                </li>
              ))}
            </ul>
            <h3>Category feedback</h3>
            {source.feedback.length === 0 ? (
              <p className="muted">No confirmed category yet.</p>
            ) : (
              <ul>
                {source.feedback.map((f) => (
                  <li key={f.id}>
                    {f.method}: {name(f.user_category)}
                    {f.proposed_category ? ` (suggested ${name(f.proposed_category)})` : ""}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </QueryContent>
    </dialog>
  );
}
