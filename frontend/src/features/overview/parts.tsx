import { Amount, MissingValue, ReasonBadge } from "../../shared/ui/values";
import type { Quality, Total } from "./api";

/** A report total: value (or missing), plus a "Partial" badge when the total is incomplete. */
export function TotalValue({ total, currency }: { total: Total | undefined; currency: string }) {
  if (!total) return <MissingValue reason="input_unknown" />;
  if (total.status === "not_applicable") {
    return (
      <span className="missing-value">
        N/A <ReasonBadge reason={total.reason ?? "not_applicable"} />
      </span>
    );
  }
  return (
    <>
      <Amount value={total.value} currency={currency} reason={total.reason} />
      {total.status === "partial" && total.value !== null && (
        <>
          {" "}
          <span className="badge badge-partial">Partial</span>
        </>
      )}
    </>
  );
}

export function QualityBadge({
  quality,
  reason,
}: {
  quality: Quality;
  reason?: string | null | undefined;
}) {
  if (quality === "ok") return <span className="badge badge-ok">OK</span>;
  return <ReasonBadge reason={reason || quality} />;
}
