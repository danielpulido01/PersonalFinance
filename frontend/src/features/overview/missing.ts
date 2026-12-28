import type { MissingInput } from "./api";
import { reasonLabel } from "../../shared/format/reasons";

const KIND_LABELS: Record<MissingInput["kind"], string> = {
  fx_rate: "FX rate",
  opening_balance: "Opening balance",
  market_value: "Market value",
  classification: "Classification",
};

export function describeMissing(input: MissingInput, labels: ReadonlyMap<string, string>): string {
  const parts = [`${KIND_LABELS[input.kind]}: ${reasonLabel(input.reason)}`];
  if (input.account_id) parts.push(labels.get(input.account_id) ?? "unknown account");
  if (input.kind === "market_value" && input.symbol) parts.push(input.symbol);
  if (input.kind === "fx_rate") parts.push(input.currency_pair);
  if (input.date) parts.push(`as of ${input.date}`);
  if (input.kind === "fx_rate" && input.rate_date) parts.push(`latest rate ${input.rate_date}`);
  if (input.kind === "market_value" && input.price_date) {
    parts.push(`latest price ${input.price_date}`);
  }
  if (input.count > 1) parts.push(`${input.count} items`);
  return parts.join(" · ");
}

export function accountLabels(report: { items: { account_id: string; account_label: string }[] }) {
  return new Map(report.items.map((i) => [i.account_id, i.account_label]));
}
