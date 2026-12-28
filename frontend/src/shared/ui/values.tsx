import type { components } from "../../api/schema";
import { formatMoney, isNegative, roundForDisplay, type DecimalString } from "../format/money";
import { reasonLabel, type ReasonDomain } from "../format/reasons";

type Reason = string | null | undefined;
type Domain = ReasonDomain | undefined;

/** A badge explaining why a value is missing, partial or flagged. Takes the API's code, not text. */
export function ReasonBadge({ reason, domain }: { reason: string; domain?: Domain }) {
  return <span className="badge badge-missing reason-badge">{reasonLabel(reason, domain)}</span>;
}

/** Unknown values render as an em dash plus the reason, never as 0. */
export function MissingValue({ reason, domain }: { reason?: Reason; domain?: Domain }) {
  return (
    <span className="missing-value">
      <span aria-label="Missing value">—</span>{" "}
      <ReasonBadge reason={reason || "input_unknown"} domain={domain} />
    </span>
  );
}

/** "N/A" plus the reason, for a value that cannot exist here; never a zero. */
export function NotAvailable({ reason, domain }: { reason: Reason; domain?: Domain }) {
  return (
    <span className="missing-value">
      N/A <ReasonBadge reason={reason || "input_unknown"} domain={domain} />
    </span>
  );
}

/** Marks a total that is missing some of its inputs. */
export function PartialBadge() {
  return <span className="badge badge-partial">Partial</span>;
}

const RECONCILIATION_LABEL: Record<components["schemas"]["ReconciliationStatus"], string> = {
  pending: "Reconciliation pending",
  // Missing balances are never reported as reconciled (blueprint section 4, step 7).
  unverified: "Unverified",
  reconciled: "Reconciled",
  discrepancy: "Discrepancy",
};

export function ReconciliationBadge({
  status,
}: {
  status: components["schemas"]["ReconciliationStatus"];
}) {
  return <span className={`badge recon-${status}`}>{RECONCILIATION_LABEL[status]}</span>;
}

/**
 * An amount at cent precision (the exact value is in the tooltip when it has more decimals); `null`
 * renders as {@link MissingValue}.
 */
export function Amount({
  value,
  currency,
  reason,
  domain,
  exact = false,
  showReason = true,
}: {
  value: DecimalString | null | undefined;
  currency?: string | null;
  reason?: Reason;
  domain?: Domain;
  /** Show every decimal, for amounts that are compared or checked one by one. */
  exact?: boolean;
  /** False where the page explains missing values elsewhere: they are only a dash then. */
  showReason?: boolean;
}) {
  if (value === null || value === undefined) {
    if (!showReason) return <span aria-label="Missing value">—</span>;
    return <MissingValue reason={reason} domain={domain} />;
  }
  const shown = exact ? value : roundForDisplay(value);
  return (
    <span
      className={`amount${isNegative(value) ? " amount-negative" : ""}`}
      title={shown === value ? undefined : `Exact: ${formatMoney(value, currency)}`}
    >
      {formatMoney(shown, currency)}
    </span>
  );
}
