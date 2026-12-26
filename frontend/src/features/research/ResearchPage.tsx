import { useWatchlist } from "./api";
import { FilingSearch } from "./FilingSearch";
import { MacroCharts } from "./MacroCharts";
import { MetricComparison } from "./MetricComparison";
import { Watchlist } from "./Watchlist";

// TODO(WI-22): question + grounded answer with expandable cited sources.
export function ResearchPage() {
  const watchlist = useWatchlist();
  const issuers = watchlist.data ?? [];
  return (
    <section aria-labelledby="page-title">
      <h1 id="page-title">Research</h1>
      <p className="scope-banner" role="note" aria-label="Data scope">
        <strong>Public research only.</strong> This page uses public SEC EDGAR and FRED data. Your
        private accounts, transactions and holdings are never read or sent here, and no AI model
        key is required.
      </p>
      <Watchlist />
      <MetricComparison issuers={issuers} />
      <MacroCharts />
      <FilingSearch issuers={issuers} />
    </section>
  );
}
