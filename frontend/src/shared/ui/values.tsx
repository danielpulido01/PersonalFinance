import { formatMoney, isNegative, roundForDisplay, type DecimalString } from "../format/money";
import { reasonLabel } from "../format/reasons";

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
