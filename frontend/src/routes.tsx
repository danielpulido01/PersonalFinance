import type { RouteObject } from "react-router";
import { Layout } from "./components/Layout";
import { ImportsPage } from "./features/imports/ImportsPage";
import { InvestmentsPage } from "./features/investments/InvestmentsPage";
import { OverviewPage } from "./features/overview/OverviewPage";
import { ResearchPage } from "./features/research/ResearchPage";
import { SettingsPage } from "./features/settings/SettingsPage";
import { TransactionsPage } from "./features/transactions/TransactionsPage";
import { PlaceholderPage } from "./components/PlaceholderPage";

export const routes: RouteObject[] = [
  {
    path: "/",
    element: <Layout />,
    children: [
      { index: true, element: <OverviewPage /> },
      { path: "transactions", element: <TransactionsPage /> },
      { path: "imports", element: <ImportsPage /> },
      { path: "investments", element: <InvestmentsPage /> },
      { path: "research", element: <ResearchPage /> },
      { path: "settings", element: <SettingsPage /> },
      { path: "*", element: <PlaceholderPage title="Not found" /> },
    ],
  },
];
