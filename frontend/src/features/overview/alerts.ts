import type { CashFlowReport, MissingInput, NetWorthReport, ReconciliationResult } from "./api";
import { reasonLabel } from "../../shared/format/reasons";
import { affectedCount } from "./missing";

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

type Kind = MissingInput["kind"];
type InputOf<K extends Kind> = Extract<MissingInput, { kind: K }>;

function isKind<K extends Kind>(input: MissingInput, kind: K): input is InputOf<K> {
  return input.kind === kind;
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
  const ofKind = <K extends Kind>(kind: K) =>
    inputs.flatMap(({ source, m }) => (isKind(m, kind) ? [{ source, m }] : []));
  const alerts: DataQualityAlert[] = [];

  const stale = ofKind("fx_rate").filter(({ m }) => m.reason === "stale");
  if (stale.length > 0) {
    alerts.push({
      id: "stale-fx",
      severity: "warning",
      title: "Stale FX rates in use",
      details: uniq(
        stale.map(({ source, m }) => {
          const subject = m.account_id ? ` for ${name(m.account_id)}` : "";
          const rate = m.rate_date ? `latest rate ${m.rate_date}` : "rate date unknown";
          return `${m.currency_pair}${subject} (${source}): ${rate}`;
        }),
      ),
    });
  }

  const missingFx = ofKind("fx_rate").filter(({ m }) => m.reason !== "stale");
  if (missingFx.length > 0) {
    const count = missingFx.reduce((n, { m }) => n + affectedCount(m), 0);
    alerts.push({
      id: "missing-fx",
      severity: "critical",
      title: `Missing FX rates (${count} item${count === 1 ? "" : "s"} excluded from totals)`,
      details: uniq(
        missingFx.map(
          ({ source, m }) =>
            `${m.currency_pair} on ${m.date} (${source}): ${reasonLabel(m.reason)}`,
        ),
      ),
    });
  }

  const suspense = ofKind("classification");
  if (suspense.length > 0) {
    const perAccount = new Map<string, number>();
    for (const { source, m } of suspense) {
      const key = m.account_id;
      if (source === "cash flow")
        perAccount.set(key, Math.max(perAccount.get(key) ?? 0, affectedCount(m)));
      else if (!perAccount.has(key)) perAccount.set(key, 0);
    }
    alerts.push({
      id: "suspense",
      severity: "warning",
      title: "Unclassified suspense items need review",
      details: [...perAccount].map(([id, count]) =>
        count > 0 ? `${name(id)}: ${count} unreconciled item(s)` : `${name(id)}: non-zero balance`,
      ),
    });
  }

  const opening = ofKind("opening_balance");
  if (opening.length > 0) {
    alerts.push({
      id: "opening-balance",
      severity: "warning",
      title: "Accounts missing an opening balance (excluded from net worth)",
      details: uniq(opening.map(({ m }) => name(m.account_id))),
    });
  }

  const holding = (m: InputOf<"market_value">) =>
    m.symbol ? `${m.symbol} (${name(m.account_id)})` : name(m.account_id);
  const stalePrice = ofKind("market_value").filter(({ m }) => m.reason === "stale_price");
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

  const market = ofKind("market_value").filter(({ m }) => m.reason !== "stale_price");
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
