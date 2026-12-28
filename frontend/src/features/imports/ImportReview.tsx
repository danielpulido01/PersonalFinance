import { Fragment, useState } from "react";
import { formatMoney } from "../../shared/format/money";
import {
  REVIEWABLE,
  useApproveImport,
  useImportDetail,
  useImportRows,
  type DecisionAction,
  type ImportDetail,
  type MatchedEvent,
  type StagedRow,
} from "./api";
import { queryState } from "../../shared/asyncState";
import { QueryContent } from "../../shared/ui/QuerySection";
import { Amount, ReconciliationBadge } from "../../shared/ui/values";
import { errorCode, errorText } from "../../shared/errors";
import { JobStatus, StageBadge } from "./badges";
import {
  ACTION_LABEL,
  ALLOWED_ACTIONS,
  STATUS_LABEL,
  buildDecisions,
  effectiveAction,
  reviewTotals,
  type Choices,
} from "./decisions";

type Filter = "all" | "errors" | "duplicates";

const DONE: ReadonlySet<ImportDetail["status"]> = new Set([
  "approved",
  "posted",
  "reconciled",
  "discrepancy",
]);

/** As in the file, to the last decimal. The errors column explains a missing amount. */
function StagedAmount({ value, currency }: { value: string | null; currency: string | null }) {
  return <Amount value={value} currency={currency} exact showReason={false} />;
}

function Counters({ detail }: { detail: ImportDetail }) {
  const c = detail.counters;
  const show = (v: number | null | undefined) => (v === null || v === undefined ? "—" : String(v));
  return (
    <dl className="counters counters-row">
      <dt>Rows</dt>
      <dd>{show(c.rows)}</dd>
      <dt>Valid</dt>
      <dd>{show(c.valid)}</dd>
      <dt>Invalid</dt>
      <dd>{show(c.invalid)}</dd>
      <dt>Duplicates</dt>
      <dd>{show(c.duplicates)}</dd>
      <dt>Possible duplicates</dt>
      <dd>{show(c.duplicate_candidates)}</dd>
      {c.accepted !== null && c.accepted !== undefined && (
        <>
          <dt>Accepted</dt>
          <dd>{show(c.accepted)}</dd>
          <dt>Skipped</dt>
          <dd>{show(c.skipped)}</dd>
          <dt>Quarantined/rejected</dt>
          <dd>{show(c.rejected)}</dd>
        </>
      )}
    </dl>
  );
}

/** Side-by-side: the row in this file vs the event that was already imported. */
function DuplicateComparison({ row, matched }: { row: StagedRow; matched: MatchedEvent | null }) {
  return (
    <div className="table-scroll">
      <table className="data-table comparison" aria-label={`Row ${row.row_number} comparison`}>
        <thead>
          <tr>
            <th scope="col">Field</th>
            <th scope="col">This file (row {row.row_number})</th>
            <th scope="col">Already imported</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <th scope="row">Booked</th>
            <td>{row.booked_date ?? "—"}</td>
            <td>{matched?.booked_date ?? "—"}</td>
          </tr>
          <tr>
            <th scope="row">Amount</th>
            <td>
              <StagedAmount value={row.amount} currency={row.currency} />
            </td>
            <td>
              {matched ? <StagedAmount value={matched.amount} currency={matched.currency} /> : "—"}
            </td>
          </tr>
          <tr>
            <th scope="row">Description</th>
            <td>{row.description ?? "—"}</td>
            <td>{matched?.description ?? "—"}</td>
          </tr>
          <tr>
            <th scope="row">Reference / ID</th>
            <td>{row.reference ?? row.external_id ?? "—"}</td>
            <td>{matched ? (matched.reference ?? matched.external_id ?? "—") : "—"}</td>
          </tr>
        </tbody>
        <caption className="muted">
          {matched
            ? `Reason: ${row.duplicate?.reason ?? "match"}; existing occurrence ${matched.occurrence}.`
            : "The matched event is no longer available."}{" "}
          Accept keeps both as separate occurrences; Skip keeps only the existing event.
        </caption>
      </table>
    </div>
  );
}

interface RowsTableProps {
  rows: StagedRow[];
  choices: Choices;
  editable: boolean;
  onChoose: (rowNumber: number, action: DecisionAction) => void;
}

function RowsTable({ rows, choices, editable, onChoose }: RowsTableProps) {
  if (rows.length === 0) return <p className="muted">No rows match this filter.</p>;
  return (
    <div className="table-scroll">
      <table className="data-table rows-table">
        <caption>Staged rows</caption>
        <thead>
          <tr>
            <th scope="col">Row</th>
            <th scope="col">Status</th>
            <th scope="col">Booked</th>
            <th scope="col">Description</th>
            <th scope="col" className="num">
              Amount
            </th>
            <th scope="col">Errors</th>
            <th scope="col">Decision</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const allowed = ALLOWED_ACTIONS[row.status] ?? [];
            const action = effectiveAction(row, choices);
            const showCompare = row.status === "duplicate_candidate" || row.status === "duplicate";
            return (
              <Fragment key={row.id}>
                <tr data-testid={`row-${row.row_number}`} className={`row-${row.status}`}>
                  <td>{row.row_number}</td>
                  <td>
                    <span className={`badge badge-row-${row.status}`}>
                      {STATUS_LABEL[row.status]}
                    </span>
                  </td>
                  <td>{row.booked_date ?? "—"}</td>
                  <td>{row.description ?? "—"}</td>
                  <td className="num">
                    <StagedAmount value={row.amount} currency={row.currency} />
                  </td>
                  <td>
                    {row.errors.length === 0 ? (
                      ""
                    ) : (
                      <ul className="row-errors">
                        {row.errors.map((e, i) => (
                          <li key={i}>
                            {e.code}
                            {e.column ? ` (${e.column})` : ""}
                          </li>
                        ))}
                      </ul>
                    )}
                  </td>
                  <td>
                    {editable && allowed.length > 0 ? (
                      <select
                        aria-label={`Decision for row ${row.row_number}`}
                        value={action ?? ""}
                        onChange={(e) => {
                          onChoose(row.row_number, e.target.value as DecisionAction);
                        }}
                      >
                        {action === null && <option value="">Decide…</option>}
                        {allowed.map((a) => (
                          <option key={a} value={a}>
                            {ACTION_LABEL[a]}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <span className="muted">{action ? ACTION_LABEL[action] : "—"}</span>
                    )}
                  </td>
                </tr>
                {showCompare && row.duplicate && (
                  <tr className="comparison-row">
                    <td colSpan={7}>
                      <DuplicateComparison
                        row={row}
                        matched={row.duplicate.matched_event ?? null}
                      />
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function filterRows(rows: StagedRow[], filter: Filter): StagedRow[] {
  if (filter === "errors") return rows.filter((r) => r.status === "invalid" || r.errors.length > 0);
  if (filter === "duplicates")
    return rows.filter((r) => r.status === "duplicate" || r.status === "duplicate_candidate");
  return rows;
}

function Review({ detail }: { detail: ImportDetail }) {
  const editable = REVIEWABLE.has(detail.status);
  const rowsQuery = useImportRows(detail.id, detail.revision);
  const approve = useApproveImport(detail.id);
  // Choices belong to one review revision: when the review changes, the owner decides again.
  const [picked, setPicked] = useState<{ revision: number; map: Record<number, DecisionAction> }>({
    revision: detail.revision,
    map: {},
  });
  const choices: Choices = picked.revision === detail.revision ? picked.map : {};
  const [filter, setFilter] = useState<Filter>("all");
  const [fxRateId, setFxRateId] = useState("");

  const code = approve.isError ? errorCode(approve.error) : null;
  const needsFx = code === "fx_rate_required" || fxRateId !== "";

  function onApprove(rows: StagedRow[]) {
    approve.mutate({
      revision: detail.revision,
      decisions: buildDecisions(rows, choices),
      // Categories are confirmed per row on the Transactions page (WI-09); keep suggestions in review here.
      accept_suggestions: false,
      ...(fxRateId.trim() ? { fx_rate_id: fxRateId.trim() } : {}),
    });
  }

  return (
    <QueryContent
      state={queryState(rowsQuery)}
      loading={<p className="muted">Loading staged rows…</p>}
      errorPrefix="Could not load rows"
    >
      {({ rows, truncated }) => {
        const totals = reviewTotals(rows, choices);
        return (
          <>
            {truncated && (
              <p role="alert" className="warning">
                Only the first {rows.length} rows are shown; remaining rows use their default
                decision.
              </p>
            )}
            <div className="segmented" role="group" aria-label="Row filter">
              {(["all", "errors", "duplicates"] as const).map((f) => (
                <label key={f}>
                  <input
                    type="radio"
                    name="row-filter"
                    checked={filter === f}
                    onChange={() => {
                      setFilter(f);
                    }}
                  />
                  {f === "all" ? "All rows" : f === "errors" ? "Errors" : "Duplicates"}
                </label>
              ))}
            </div>
            <RowsTable
              rows={filterRows(rows, filter)}
              choices={choices}
              editable={editable && !approve.isSuccess}
              onChoose={(n, a) => {
                setPicked({ revision: detail.revision, map: { ...choices, [n]: a } });
              }}
            />
            {editable && !approve.isSuccess && (
              <section className="approve-panel" aria-label="Approval">
                <h3>Totals</h3>
                <ul>
                  <li>To post: {totals.accept}</li>
                  <li>To skip: {totals.skip}</li>
                  <li>To quarantine: {totals.reject}</li>
                  <li>Undecided: {totals.undecided}</li>
                </ul>
                {totals.acceptedByCurrency.length > 0 && (
                  <ul aria-label="Net amount to post">
                    {totals.acceptedByCurrency.map((t) => (
                      <li key={t.currency}>
                        Net to post ({t.rows} rows):{" "}
                        {t.total === null ? "unavailable" : formatMoney(t.total, t.currency)}
                      </li>
                    ))}
                  </ul>
                )}
                {needsFx && (
                  <label>
                    Recorded FX rate ID (required for accounts outside the book currency)
                    <input
                      value={fxRateId}
                      onChange={(e) => {
                        setFxRateId(e.target.value);
                      }}
                    />
                  </label>
                )}
                {totals.undecided > 0 && (
                  <p className="warning">Decide every possible duplicate before approving.</p>
                )}
                <p className="muted">Nothing is posted until you approve.</p>
                <button
                  type="button"
                  className="btn-primary"
                  onClick={() => {
                    onApprove(rows);
                  }}
                  disabled={approve.isPending || totals.undecided > 0}
                >
                  {approve.isPending ? "Approving…" : `Approve and post ${totals.accept} rows`}
                </button>
                {approve.isError && (
                  <p role="alert" className="error">
                    {code === "review_changed" || code === "revision_conflict"
                      ? "The review changed since it was loaded (another import was approved). It has been reloaded; review it again."
                      : `Approval failed: ${errorText(approve.error)}`}
                  </p>
                )}
              </section>
            )}
          </>
        );
      }}
    </QueryContent>
  );
}

/** Wizard step 3-4 for one import: job status, counters, preview and the explicit approval. */
export function ImportReview({
  importId,
  reimport = false,
}: {
  importId: string;
  reimport?: boolean;
}) {
  const detail = useImportDetail(importId);
  return (
    <QueryContent
      state={queryState(detail)}
      loading={<p className="muted">Loading import…</p>}
      errorPrefix="Could not load the import"
    >
      {(loaded) => <ReviewPanel detail={loaded} reimport={reimport} />}
    </QueryContent>
  );
}

function ReviewPanel({ detail: d, reimport }: { detail: ImportDetail; reimport: boolean }) {
  const parsed = d.status !== "uploaded" && d.status !== "failed";

  return (
    <section className="import-panel" aria-labelledby="review-heading">
      <h2 id="review-heading">Import review</h2>
      {reimport && (
        <p role="status" className="notice">
          This exact file was already uploaded; showing the existing import (no new rows created).
        </p>
      )}
      <p className="status-line">
        <StageBadge status={d.status} /> <ReconciliationBadge status={d.reconciliation.status} />{" "}
        <JobStatus job={d.job} />
      </p>
      {(d.period_start || d.period_end) && (
        <p className="muted">
          Statement period: {d.period_start ?? "?"} to {d.period_end ?? "?"}
        </p>
      )}
      {d.file_error && (
        <p role="alert" className="error">
          The file could not be processed: {d.file_error_message ?? d.file_error}
        </p>
      )}
      <Counters detail={d} />
      {/* TODO(WI-08): reconciliation details (opening + movements = closing, discrepancy rows). */}
      {DONE.has(d.status) && (
        <p role="status" className="success">
          Approved and posted. Skipped and quarantined rows stay visible below.
        </p>
      )}
      {parsed && <Review key={d.id} detail={d} />}
    </section>
  );
}
