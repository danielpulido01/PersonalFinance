import { useWatchlist } from "./api";
import { AskResearch } from "./AskResearch";
import { FilingSearch } from "./FilingSearch";
import { MacroCharts } from "./MacroCharts";
import { MetricComparison } from "./MetricComparison";
import { Watchlist } from "./Watchlist";

export function ResearchPage() {
  const watchlist = useWatchlist();
  const issuers = watchlist.data ?? [];
  return (
    <section aria-labelledby="page-title">
      <header className="page-head">
        <h1 id="page-title">Research</h1>
      </header>
      <p className="scope-banner" role="note" aria-label="Data scope">
        <strong>Public research only.</strong> This page uses public SEC EDGAR and FRED data. Your
        private accounts, transactions and holdings are never read or sent here, and no AI model key
        is required (an optional model only ever receives public evidence).
      </p>
      <AskResearch issuers={issuers} />
      <Watchlist />
      <MetricComparison issuers={issuers} />
      <MacroCharts />
      <FilingSearch issuers={issuers} />
    </section>
  );
}
