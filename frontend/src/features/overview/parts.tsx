import { formatMoney, isNegative, roundForDisplay } from "../../lib/money";
import type { DecimalString } from "../../types/money";
import { reasonLabel } from "./format";
import type { Quality, Total } from "./api";

/** A badge explaining why a value is missing, partial or flagged. */
export function ReasonBadge({ reason }: { reason: string }) {
  return <span className="badge badge-missing reason-badge">{reasonLabel(reason)}</span>;
}

/** Unknown values render as an em dash plus the reason, never as 0. */
export function MissingValue({ reason }: { reason?: string | null | undefined }) {
  return (
    <span className="missing-value">
      <span aria-label="Missing value">—</span> <ReasonBadge reason={reason || "input_unknown"} />
    </span>
  );
}

/**
 * A report-currency amount at cent precision (the exact value is in the tooltip when it has more
 * decimals); `null` renders as {@link MissingValue}.
 */
export function Amount({
  value,
  currency,
  reason,
}: {
  value: DecimalString | null | undefined;
  currency?: string | null;
  reason?: string | null | undefined;
}) {
  if (value === null || value === undefined) return <MissingValue reason={reason} />;
  const shown = roundForDisplay(value);
  return (
    <span
      className={`amount${isNegative(value) ? " amount-negative" : ""}`}
      title={shown === value ? undefined : `Exact: ${formatMoney(value, currency)}`}
    >
      {formatMoney(shown, currency)}
    </span>
  );
}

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

export function Skeleton({ label, lines = 3 }: { label: string; lines?: number }) {
  return (
    <div className="skeleton" role="status" aria-label={label} aria-busy="true">
      {Array.from({ length: lines }, (_, i) => (
        <div key={i} className="skeleton-line" />
      ))}
    </div>
  );
}
