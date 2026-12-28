// Import this in a test that renders the app's routes: it loads the pages up front, so that the
// first visit to one does not spend the time that `findBy...` waits.
import "../features/imports/ImportsPage";
import "../features/investments/InvestmentsPage";
import "../features/overview/OverviewPage";
import "../features/research/ResearchPage";
import "../features/settings/SettingsPage";
import "../features/transactions/TransactionsPage";
