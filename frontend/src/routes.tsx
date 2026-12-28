import type { RouteObject } from "react-router";
import { AppError, PageError } from "./components/ErrorPage";
import { Layout } from "./components/Layout";
import { NotFoundPage } from "./components/NotFoundPage";
import { PageOutlet } from "./components/PageOutlet";
import { AuthGuard } from "./features/auth/AuthGuard";
import { LoginPage } from "./features/auth/LoginPage";
import { SetupPage } from "./features/auth/SetupPage";
import {
  ImportsPage,
  InvestmentsPage,
  OverviewPage,
  ResearchPage,
  SettingsPage,
  TransactionsPage,
} from "./pages";

export const routes: RouteObject[] = [
  {
    errorElement: <AppError />,
    children: [
      { path: "/login", element: <LoginPage /> },
      { path: "/setup", element: <SetupPage /> },
      {
        // Every app page requires a session; the API enforces this independently.
        element: <AuthGuard />,
        children: [
          {
            path: "/",
            element: <Layout />,
            children: [
              {
                // Inside the layout, so a page that fails leaves the navigation usable. Going to
                // another address clears the error.
                element: <PageOutlet />,
                errorElement: <PageError />,
                children: [
                  { index: true, element: <OverviewPage /> },
                  { path: "transactions", element: <TransactionsPage /> },
                  { path: "imports", element: <ImportsPage /> },
                  { path: "investments", element: <InvestmentsPage /> },
                  { path: "research", element: <ResearchPage /> },
                  { path: "settings", element: <SettingsPage /> },
                  { path: "*", element: <NotFoundPage /> },
                ],
              },
            ],
          },
        ],
      },
    ],
  },
];
