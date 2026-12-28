import type { JobRead, JobState } from "../generated/api.schemas";
import { getGetJobQueryOptions } from "../generated/jobs";

const FINISHED: ReadonlySet<JobState> = new Set([
  "succeeded",
  "failed",
  "cancelled",
  "dead_letter",
]);

/** The job reached a state it will not leave. */
export function isFinished(job: JobRead): boolean {
  return FINISHED.has(job.state);
}

/** One job, polled until it is finished. */
export function jobQuery(jobId: string) {
  return getGetJobQueryOptions(jobId, {
    query: {
      refetchInterval: ({ state }) => (state.data && isFinished(state.data) ? false : 2_000),
    },
  });
}
