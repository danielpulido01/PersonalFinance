import type { ReactNode } from "react";
import { Instant } from "../../shared/ui/Instant";
import type { ImportStage, Job } from "./api";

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

/** Parse job state including retry information (attempt n of max, next attempt time). */
export function JobStatus({ job }: { job: Job | null }) {
  if (!job) return <span className="muted">No parse job recorded.</span>;
  const retrying = job.state === "queued" && job.attempts > 0;
  let text: ReactNode;
  switch (job.state) {
    case "queued":
      text = retrying ? (
        <>
          {`Retrying: attempt ${job.attempts} of ${job.max_attempts} failed (${job.error_code ?? "error"}); next attempt `}
          <Instant value={job.next_run_at} />
        </>
      ) : (
        "Queued for parsing"
      );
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
