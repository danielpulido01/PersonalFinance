import type { components } from "../../api/schema";
import type { ImportStage, Job } from "./api";

type ReconciliationStatus = components["schemas"]["ReconciliationStatus"];

const STAGE_LABEL: Record<ImportStage, string> = {
  uploaded: "Uploaded",
  validated: "Validated",
  review_required: "Review required",
  approved: "Approved",
  posted: "Posted",
  reconciled: "Reconciled",
  discrepancy: "Discrepancy",
  failed: "Failed",
};

export function StageBadge({ status }: { status: ImportStage }) {
  return <span className={`badge badge-stage-${status}`}>{STAGE_LABEL[status]}</span>;
}

const RECON_LABEL: Record<ReconciliationStatus, string> = {
  pending: "Reconciliation pending",
  // Missing balances are never reported as reconciled (blueprint section 4, step 7).
  unverified: "Unverified",
  reconciled: "Reconciled",
  discrepancy: "Discrepancy",
};

export function ReconciliationBadge({ status }: { status: ReconciliationStatus }) {
  return (
    <span
      className={`badge badge-recon-${status}${status === "unverified" ? " badge-missing" : ""}`}
    >
      {RECON_LABEL[status]}
    </span>
  );
}

function formatTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

/** Parse job state including retry information (attempt n of max, next attempt time). */
export function JobStatus({ job }: { job: Job | null }) {
  if (!job) return <span className="muted">No parse job recorded.</span>;
  const retrying = job.state === "queued" && job.attempts > 0;
  let text: string;
  switch (job.state) {
    case "queued":
      text = retrying
        ? `Retrying: attempt ${job.attempts} of ${job.max_attempts} failed (${job.error_code ?? "error"}); next attempt ${formatTime(job.next_run_at)}`
        : "Queued for parsing";
      break;
    case "running":
      text = `Parsing (attempt ${job.attempts} of ${job.max_attempts})`;
      break;
    case "succeeded":
      text = "Parsed";
      break;
    case "dead_letter":
      text = `Parsing gave up after ${job.attempts} attempts (${job.error_code ?? "error"})`;
      break;
    case "failed":
      text = `Parsing failed (${job.error_code ?? "error"})`;
      break;
    case "cancelled":
      text = "Parsing cancelled";
      break;
  }
  return (
    <span role="status" className={`job-status job-${job.state}`}>
      {text}
    </span>
  );
}
