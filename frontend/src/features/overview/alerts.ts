import type { CashFlowReport, MissingInput, NetWorthReport, ReconciliationResult } from "./api";
import { reasonLabel } from "../../shared/format/reasons";

export type AlertSeverity = "warning" | "critical";

export interface DataQualityAlert {
  id: string;
  severity: AlertSeverity;
  title: string;
  details: string[];
}

function labelsOf(
  ...reports: ({ items: { account_id: string; account_label: string }[] } | undefined)[]
) {
  const map = new Map<string, string>();
  for (const r of reports) for (const i of r?.items ?? []) map.set(i.account_id, i.account_label);
  return map;
}

function uniq(values: string[]): string[] {
  return [...new Set(values)];
}

/**
 * Data-quality alerts derived from the finance reports' missing inputs and the accounts'
 * statement reconciliation: stale/missing FX, suspense items, missing opening balances or market
 * values, and unreconciled accounts.
 */
export function buildAlerts(
  cashFlow: CashFlowReport | undefined,
  netWorth: NetWorthReport | undefined,
  reconciliations: ReconciliationResult[],
): DataQualityAlert[] {
  const labels = labelsOf(cashFlow, netWorth);
  for (const r of reconciliations) labels.set(r.account.id, r.account.label);
  const name = (id: string | null | undefined) => (id ? (labels.get(id) ?? "unknown account") : "");
  const inputs: { source: "cash flow" | "net worth"; m: MissingInput }[] = [
    ...(cashFlow?.missing_inputs ?? []).map((m) => ({ source: "cash flow" as const, m })),
    ...(netWorth?.missing_inputs ?? []).map((m) => ({ source: "net worth" as const, m })),
  ];
  const alerts: DataQualityAlert[] = [];

  const stale = inputs.filter(({ m }) => m.reason === "stale");
  if (stale.length > 0) {
    alerts.push({
      id: "stale-fx",
      severity: "warning",
      title: "Stale FX rates in use",
      details: uniq(
        stale.map(({ source, m }) => {
          const subject = m.account_id ? ` for ${name(m.account_id)}` : "";
          const rate = m.rate_date ? `latest rate ${m.rate_date}` : "rate date unknown";
          return `${m.currency_pair ?? "FX"}${subject} (${source}): ${rate}`;
        }),
      ),
    });
  }

  const missingFx = inputs.filter(({ m }) => m.kind === "fx_rate" && m.reason !== "stale");
  if (missingFx.length > 0) {
    const count = missingFx.reduce((n, { m }) => n + m.count, 0);
    alerts.push({
      id: "missing-fx",
      severity: "critical",
      title: `Missing FX rates (${count} item${count === 1 ? "" : "s"} excluded from totals)`,
      details: uniq(
        missingFx.map(
          ({ source, m }) =>
            `${m.currency_pair ?? "FX"} on ${m.date ?? "unknown date"} (${source}): ${reasonLabel(m.reason)}`,
        ),
      ),
    });
  }

  const suspense = inputs.filter(({ m }) => m.kind === "classification");
  if (suspense.length > 0) {
    const perAccount = new Map<string, number>();
    for (const { source, m } of suspense) {
      const key = m.account_id ?? "";
      if (source === "cash flow") perAccount.set(key, Math.max(perAccount.get(key) ?? 0, m.count));
      else if (!perAccount.has(key)) perAccount.set(key, 0);
    }
    alerts.push({
      id: "suspense",
      severity: "warning",
      title: "Unclassified suspense items need review",
      details: [...perAccount].map(([id, count]) =>
        count > 0
          ? `${name(id) || "Suspense"}: ${count} unreconciled item(s)`
          : `${name(id) || "Suspense"}: non-zero balance`,
      ),
    });
  }

  const opening = inputs.filter(({ m }) => m.kind === "opening_balance");
  if (opening.length > 0) {
    alerts.push({
      id: "opening-balance",
      severity: "warning",
      title: "Accounts missing an opening balance (excluded from net worth)",
      details: uniq(opening.map(({ m }) => name(m.account_id))),
    });
  }

  const holding = (m: MissingInput) =>
    m.symbol ? `${m.symbol} (${name(m.account_id)})` : name(m.account_id);
  const stalePrice = inputs.filter(({ m }) => m.reason === "stale_price");
  if (stalePrice.length > 0) {
    alerts.push({
      id: "stale-price",
      severity: "warning",
      title: "Stale prices in use",
      details: uniq(
        stalePrice.map(({ m }) => `${holding(m)}: latest price ${m.price_date ?? "date unknown"}`),
      ),
    });
  }

  const market = inputs.filter(({ m }) => m.kind === "market_value" && m.reason !== "stale_price");
  if (market.length > 0) {
    alerts.push({
      id: "market-value",
      severity: "warning",
      title: "Holdings without a market value (excluded from net worth)",
      details: uniq(market.map(({ m }) => holding(m))),
    });
  }

  const discrepancies = reconciliations.filter((r) => r.data?.status === "discrepancy");
  if (discrepancies.length > 0) {
    alerts.push({
      id: "reconciliation-discrepancy",
      severity: "critical",
      title: "Accounts do not reconcile with their statements",
      details: discrepancies.map(
        (r) => `${r.account.label}: last reconciled ${r.data?.last_reconciled_date ?? "never"}`,
      ),
    });
  }
  const unverified = reconciliations.filter((r) => r.data?.status === "unverified");
  if (unverified.length > 0) {
    alerts.push({
      id: "reconciliation-unverified",
      severity: "warning",
      title: "Accounts not verified against a statement balance",
      details: unverified.map((r) => r.account.label),
    });
  }
  return alerts;
}
