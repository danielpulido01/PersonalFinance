import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse, type HttpHandler } from "msw/http";
import { describe, expect, it, vi } from "vitest";
import { AUTH_STATUS_KEY } from "./api/auth";
import { createQueryClient } from "./api/queryClient";
import {
  ACCOUNT,
  IMPORT_ID,
  PROFILE,
  ROWS,
  detail,
  job,
  summary,
} from "./features/imports/fixtures";
import { holdings, performance } from "./features/investments/fixtures";
import { cashFlow, netWorth, reconciliation } from "./features/overview/fixtures";
import { PHRASE, settingsOverview } from "./features/settings/fixtures";
import { reviewItem } from "./features/transactions/fixtures";
import { AUTHED, SIGNED_OUT, WORKSPACE } from "./test/fixtures";
import { APP_HANDLERS } from "./test/handlers";
import { createTestQueryClient } from "./test/queryClient";
import { renderApp } from "./test/renderApp";
import { apiError, queriesTo, requestsTo, mockApi } from "./test/server";

// What one page changes must reach the others. All data is SYNTHETIC; no network is used.

const APPROVE = `/api/v1/imports/${IMPORT_ID}/approve`;
const NET_WORTH = "/api/v1/finance/net-worth";
const CASH_FLOW = "/api/v1/finance/cash-flow";
const HOLDINGS = "/api/v1/portfolio/holdings";
const PERFORMANCE = "/api/v1/portfolio/performance";
const REVIEW = "/api/v1/transactions/review";
const RECONCILIATION = `/api/v1/accounts/${ACCOUNT.id}/reconciliation`;
const REPORTS = [NET_WORTH, CASH_FLOW, HOLDINGS, PERFORMANCE, REVIEW, RECONCILIATION];

/** What the pages keep in the cache, by the first part of the query key. */
const PRIVATE_RESOURCES = [
  "accounts",
  "categories",
  "finance",
  "import-profiles",
  "imports",
  "portfolio",
  "reconciliation",
  "research",
  "settings",
  "transactions-review",
  "workspace",
];

const SUGGESTED = reviewItem({ account_id: ACCOUNT.id, description: "SYNTHETIC GROCERY" });

/** An API with data for every page; `extra` handlers win. */
function mockAppApi(...extra: HttpHandler[]) {
  mockApi(
    ...extra,
    ...APP_HANDLERS,
    http.get("/api/v1/accounts", () => HttpResponse.json([ACCOUNT])),
    http.get("/api/v1/categories", () => HttpResponse.json([])),
    http.get("/api/v1/import-profiles", () => HttpResponse.json([PROFILE])),
    http.get("/api/v1/imports", () => HttpResponse.json([])),
    http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(detail())),
    http.get(`/api/v1/imports/${IMPORT_ID}/rows`, () =>
      HttpResponse.json({ items: ROWS.slice(0, 2), next_cursor: null }),
    ),
    http.get(NET_WORTH, () => HttpResponse.json(netWorth())),
    http.get(CASH_FLOW, () => HttpResponse.json(cashFlow())),
    http.get(HOLDINGS, () => HttpResponse.json(holdings())),
    http.get(PERFORMANCE, () => HttpResponse.json(performance())),
    http.get(REVIEW, () => HttpResponse.json({ items: [SUGGESTED], next_cursor: null })),
    http.get(RECONCILIATION, () =>
      HttpResponse.json(reconciliation(ACCOUNT.id, "reconciled", "2026-03-31")),
    ),
  );
}

/** How often the app has loaded this address. */
const count = (path: string) => requestsTo(`GET ${path}`).length;

/** Go to a page through the navigation. */
async function go(page: string) {
  await userEvent.click(await screen.findByRole("link", { name: page }));
  await screen.findByRole("heading", { level: 1, name: page });
}

/** Open the three report pages, so that every report is cached once. */
async function loadReports() {
  for (const page of ["Overview", "Investments", "Transactions"]) await go(page);
  await waitFor(() => {
    expect(REPORTS.map(count)).toEqual(REPORTS.map(() => 1));
  });
}

describe("the time zone of the workspace", () => {
  it("decides the last day of the periods, also after it is changed in Settings", async () => {
    // At this moment the two zones are two days apart, so the browser's own day is never enough.
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-04-01T10:30:00Z") });
    let workspace = { ...WORKSPACE, timezone: "Pacific/Kiritimati" };
    mockAppApi(
      http.get("/api/v1/workspace", () => HttpResponse.json(workspace)),
      http.get("/api/v1/settings", () => apiError(500, "x", "Not used.")),
      http.patch("/api/v1/workspace", async ({ request }) => {
        workspace = { ...workspace, ...((await request.json()) as typeof workspace) };
        return HttpResponse.json(workspace);
      }),
    );
    renderApp("/");
    const lastDays = (path: string) => queriesTo(`GET ${path}`).map((query) => query.get("end"));
    await waitFor(() => {
      expect(lastDays(CASH_FLOW)).toEqual(["2026-04-02"]);
    });
    await go("Investments");
    await waitFor(() => {
      expect(lastDays(PERFORMANCE)).toEqual(["2026-04-02"]);
    });

    await go("Settings");
    await userEvent.selectOptions(
      await screen.findByRole("combobox", { name: "Time zone" }),
      "Pacific/Pago_Pago",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save time zone" }));
    await screen.findByText("Time zone saved.");

    await go("Overview");
    await waitFor(() => {
      expect(lastDays(CASH_FLOW)).toEqual(["2026-04-02", "2026-03-31"]);
      // Net worth has no date in its request: the API's own "today" changed.
      expect(count(NET_WORTH)).toBe(2);
    });
    await go("Investments");
    await waitFor(() => {
      expect(lastDays(PERFORMANCE)).toEqual(["2026-04-02", "2026-03-31"]);
    });
  });
});

describe("after an action that posts to the ledger", () => {
  const posted = {
    import_id: IMPORT_ID,
    status: "posted",
    revision: 3,
    accepted: 2,
    skipped: 0,
    rejected: 0,
    entry_ids: [],
    replayed: false,
  };

  it("refetches Overview, Investments and Transactions once an import is approved", async () => {
    mockAppApi(
      http.get("/api/v1/imports", () => HttpResponse.json([summary()])),
      http.post(APPROVE, () => HttpResponse.json(posted, { status: 201 })),
    );
    renderApp("/");
    await loadReports();
    await go("Imports");
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));
    await userEvent.click(await screen.findByRole("button", { name: /Approve and post/ }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /Approv/ })).not.toBeInTheDocument();
    });
    for (const page of ["Overview", "Investments", "Transactions"]) await go(page);
    await waitFor(() => {
      expect(REPORTS.map(count)).toEqual(REPORTS.map(() => 2));
    });
  });

  it("keeps the figures on screen, with a warning, when they cannot be refreshed", async () => {
    let down = false;
    const unlessDown = (body: object) => () =>
      down ? apiError(500, "boom") : HttpResponse.json(body);
    mockAppApi(
      http.get("/api/v1/imports", () => HttpResponse.json([summary()])),
      http.post(APPROVE, () => HttpResponse.json(posted, { status: 201 })),
      http.get(NET_WORTH, unlessDown(netWorth())),
      http.get(HOLDINGS, unlessDown(holdings())),
      http.get(REVIEW, unlessDown({ items: [SUGGESTED], next_cursor: null })),
    );
    renderApp("/");
    await loadReports();
    await go("Imports");
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));
    down = true;
    await userEvent.click(await screen.findByRole("button", { name: /Approve and post/ }));
    await waitFor(() => {
      expect(requestsTo(`POST ${APPROVE}`)).toHaveLength(1);
    });

    await go("Overview");
    expect(await screen.findByText(/^Net worth could not be loaded: Synthetic/)).toHaveTextContent(
      "Net worth could not be loaded: Synthetic failure. The last data loaded is still shown.",
    );
    expect(screen.getByRole("table", { name: "Cash balances" })).toBeInTheDocument();
    await go("Investments");
    expect(await screen.findByText(/^Holdings could not be loaded/)).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Holdings" })).toBeInTheDocument();
    await go("Transactions");
    expect(await screen.findByText(/The last data loaded is still shown/)).toBeInTheDocument();
    expect(screen.getByText("SYNTHETIC GROCERY")).toBeInTheDocument();
  });

  it("reloads the review when the approval fails", async () => {
    mockAppApi(http.post(APPROVE, () => apiError(409, "revision_conflict")));
    renderApp(`/imports?import=${IMPORT_ID}`);
    await userEvent.click(await screen.findByRole("button", { name: /Approve and post/ }));
    expect(await screen.findByText(/It has been reloaded; review it again/)).toBeInTheDocument();
    expect(count(`/api/v1/imports/${IMPORT_ID}`)).toBe(2);
  });

  it.each([
    [
      "Accept",
      "/api/v1/transactions/review/ev-1/category",
      {
        event_id: "ev-1",
        entry_id: "entry-2",
        previous_entry_id: "entry-1",
        category_id: "cat-1",
        method: "rule_accepted",
        changed: true,
      },
    ],
    [
      "Accept all suggestions",
      "/api/v1/transactions/review/apply-suggestions",
      { applied: [], skipped: 0 },
    ],
  ])("refetches the reports after “%s”", async (button, path, body) => {
    mockAppApi(http.post(path, () => HttpResponse.json(body)));
    renderApp("/");
    await loadReports();
    await userEvent.click(await screen.findByRole("button", { name: button }));
    await waitFor(() => {
      expect(count(REVIEW)).toBe(2);
    });
    for (const page of ["Overview", "Investments"]) await go(page);
    await waitFor(() => {
      expect(REPORTS.map(count)).toEqual(REPORTS.map(() => 2));
    });
  });
});

describe("private data", () => {
  it.each([
    { action: "logout", button: "Log out", next: "Sign in", after: SIGNED_OUT },
    {
      action: "a purge",
      button: "Permanently delete private data",
      next: "Set up Wealth Intelligence",
      after: { setup_required: true, authenticated: false },
    },
  ])("leaves the cache at $action; the session check stays", async ({ button, next, after }) => {
    let session = AUTHED;
    const end = (response: Response) => () => {
      session = after;
      return response;
    };
    mockAppApi(
      http.get("/api/v1/auth/status", () => HttpResponse.json(session)),
      // Without a session the API answers nothing else; with one the handlers below do.
      http.get("/api/v1/*", () => (session === AUTHED ? undefined : apiError(401, "unauthorized"))),
      http.get("/api/v1/settings", () => HttpResponse.json(settingsOverview())),
      http.get("/api/v1/research/watchlist", () => HttpResponse.json([])),
      http.get("/api/v1/research/macro/:id", () => apiError(404, "not_found")),
      http.post("/api/v1/auth/logout", end(new HttpResponse(null, { status: 204 }))),
      http.post("/api/v1/settings/purge", end(HttpResponse.json({ purged: true }))),
    );
    const queryClient = createTestQueryClient();
    const cache = queryClient.getQueryCache();
    renderApp("/", queryClient);
    await loadReports();
    for (const page of ["Imports", "Research", "Settings"]) await go(page);
    await userEvent.type(await screen.findByLabelText(/to confirm/), PHRASE);
    await userEvent.type(screen.getByLabelText(/Password/), "synthetic-pass");
    // Whatever is not the session check is private, also under a key that no page uses.
    queryClient.setQueryData(["/api/v1/something"], { amount: "1.00" });

    const auth = cache.find({ queryKey: AUTH_STATUS_KEY });
    expect(auth).toBeDefined();
    const resources = new Set(cache.getAll().map((query) => query.queryKey[0]));
    for (const resource of PRIVATE_RESOURCES) expect(resources).toContain(resource);

    await userEvent.click(screen.getByRole("button", { name: button }));
    await screen.findByRole("heading", { name: next });
    const withData = cache.getAll().filter((query) => query.state.data !== undefined);
    expect(withData.map((query) => query.queryKey)).toEqual([AUTH_STATUS_KEY]);
    expect(withData[0]).toBe(auth);
    expect(queryClient.getQueryData(AUTH_STATUS_KEY)).toEqual(after);
  });
});

describe("shared lists", () => {
  it("does not hand the active accounts to a page that asks for all of them", async () => {
    mockAppApi();
    renderApp("/imports");
    await screen.findByRole("option", { name: /Synthetic card/ });
    await go("Transactions");
    await waitFor(() => {
      expect(queriesTo("GET /api/v1/accounts").map(String)).toEqual(["status=active", ""]);
    });
  });

  it("updates the import history when a parse job finishes", async () => {
    let state: "running" | "succeeded" = "running";
    mockAppApi(
      http.get("/api/v1/imports", () => {
        const current = summary({ status: state === "running" ? "uploaded" : "review_required" });
        const response = HttpResponse.json([{ ...current, job: job({ state }) }]);
        state = "succeeded";
        return response;
      }),
    );
    renderApp("/imports");
    expect(await screen.findByText("Uploaded", { selector: ".badge" })).toBeInTheDocument();
    expect(await screen.findByText("Review required", {}, { timeout: 4000 })).toBeInTheDocument();
  });
});

describe("temporary API failures", () => {
  it("are retried for the reports too", async () => {
    let failed = false;
    mockAppApi(
      http.get(NET_WORTH, () => {
        if (failed) return HttpResponse.json(netWorth());
        failed = true;
        return apiError(503, "unavailable");
      }),
    );
    renderApp("/", createQueryClient());
    expect(
      await screen.findByText(/Ledger sign: debts are negative/, {}, { timeout: 4000 }),
    ).toBeInTheDocument();
  });
});
