import type { ReactNode } from "react";
import { roundForDisplay } from "../../shared/format/money";
import { formatPercent } from "../../shared/format/money";
import { Amount, NotAvailable } from "../../shared/ui/values";
import type { PerformanceMetric } from "./api";

/** A metric: money or ratio value when available, otherwise N/A with its reason. */
export function MetricValue({
  metric,
  kind,
  currency,
}: {
  metric: PerformanceMetric;
  kind: "money" | "ratio";
  currency?: string;
}) {
  if (metric.status !== "available" || metric.value === null) {
    return <NotAvailable reason={metric.reason} domain="portfolio" />;
  }
  if (kind === "ratio")
    return (
      <span className="amount" title={`Exact: ${formatPercent(metric.value)}`}>
        {formatPercent(roundForDisplay(metric.value, 4))}
      </span>
    );
  return <Amount value={metric.value} currency={currency ?? null} />;
}

/** "Complete" or "Partial" coverage label (text + badge, never color alone). */
export function CoverageLabel({
  status,
  children,
}: {
  status: "complete" | "partial";
  children?: ReactNode;
}) {
  return (
    <p className="muted coverage-label" data-coverage={status}>
      {status === "complete" ? (
        <span className="badge badge-ok">Complete coverage</span>
      ) : (
        <span className="badge badge-partial">Partial coverage</span>
      )}
      {children ? <> {children}</> : null}
    </p>
  );
}

export function Badges({ labels }: { labels: string[] }) {
  if (labels.length === 0) return <span className="badge badge-ok">OK</span>;
  return (
    <span className="badge-list">
      {labels.map((l) => (
        <span key={l} className="badge badge-missing reason-badge">
          {l}
        </span>
      ))}
    </span>
  );
}
