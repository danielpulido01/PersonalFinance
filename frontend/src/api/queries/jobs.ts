import { queryOptions } from "@tanstack/react-query";
import { api } from "../client";
import type { components } from "../schema";

export type Job = components["schemas"]["JobRead"];
export type JobState = components["schemas"]["JobState"];

const FINISHED: ReadonlySet<JobState> = new Set([
  "succeeded",
  "failed",
  "cancelled",
  "dead_letter",
]);

/** The job reached a state it will not leave. */
export function isFinished(job: Job): boolean {
  return FINISHED.has(job.state);
}

/** One job, polled until it is finished. */
export function jobQuery(jobId: string) {
  return queryOptions({
    queryKey: ["jobs", jobId],
    queryFn: () => api.get<Job>(`/jobs/${jobId}`),
    refetchInterval: ({ state }) => (state.data && isFinished(state.data) ? false : 2_000),
  });
}
