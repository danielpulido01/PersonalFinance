import { lazy } from "react";

// Every page behind the login is its own download, so signing in does not fetch the chart library.
// `React.lazy` starts a download when the page renders, which is after AuthGuard let it through.
// The `lazy` of React Router starts it when the address matches, also without a session.

export const OverviewPage = lazy(async () => ({
  default: (await import("./features/overview/OverviewPage")).OverviewPage,
}));
export const TransactionsPage = lazy(async () => ({
  default: (await import("./features/transactions/TransactionsPage")).TransactionsPage,
}));
export const ImportsPage = lazy(async () => ({
  default: (await import("./features/imports/ImportsPage")).ImportsPage,
}));
export const InvestmentsPage = lazy(async () => ({
  default: (await import("./features/investments/InvestmentsPage")).InvestmentsPage,
}));
export const ResearchPage = lazy(async () => ({
  default: (await import("./features/research/ResearchPage")).ResearchPage,
}));
export const SettingsPage = lazy(async () => ({
  default: (await import("./features/settings/SettingsPage")).SettingsPage,
}));
