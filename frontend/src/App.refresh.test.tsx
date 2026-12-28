import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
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
import { WORKSPACE } from "./test/fixtures";
import { cashFlow, netWorth, reconciliation } from "./features/overview/fixtures";
import { routes } from "./routes";
import { AUTHED, HEALTH, json, stubApi, type Handler } from "./test/fetchStub";
import "./test/pages";
import { createTestQueryClient } from "./test/queryClient";

// What one page changes must reach the others. All data is SYNTHETIC; fetch is stubbed per route.

const APPROVE = `POST /api/v1/imports/${IMPORT_ID}/approve`;
const NET_WORTH = "GET /api/v1/finance/net-worth";
const CASH_FLOW = "GET /api/v1/finance/cash-flow";
const HOLDINGS = "GET /api/v1/portfolio/holdings";
const PERFORMANCE = "GET /api/v1/portfolio/performance";
const REVIEW = "GET /api/v1/transactions/review";
const RECONCILIATION = `GET /api/v1/accounts/${ACCOUNT.id}/reconciliation`;
const REPORTS = [NET_WORTH, CASH_FLOW, HOLDINGS, PERFORMANCE, REVIEW, RECONCILIATION];

const SUGGESTED = {
  event_id: "ev-1",
  booked_date: "2026-04-02",
  account_id: ACCOUNT.id,
  account_label: ACCOUNT.label,
  account_subtype: "credit_card",
  description: "SYNTHETIC GROCERY",
  amount: "-84.17",
  currency: "USD",
  entry_id: "entry-1",
  category_id: null,
  category_path: null,
  flow_group: null,
  review_status: "suggested",
  can_categorize: true,
  cannot_categorize_reason: null,
  feedback_method: null,
  suggestion: {
    category_id: "cat-1",
    category_path: "Living / Groceries",
    method: "rule",
    reason: "Synthetic rule",
    rule_id: "rule-1",
    rule_version: 1,
  },
  transfer_status: null,
  lineage: {
    import_batch_id: null,
    staged_row_id: null,
    row_number: null,
    source_namespace: "statement",
  },
};

function failure(code: string, status: number) {
  return json({ code, message: "Synthetic failure.", field: null, request_id: null }, status);
}

function renderApp(path: string, extra: Record<string, Handler> = {}, retries = false) {
  const fetchMock = stubApi({
    "GET /api/v1/auth/status": () => json(AUTHED),
    "GET /api/v1/health": () => json(HEALTH),
    "GET /api/v1/workspace": () => json(WORKSPACE),
    "GET /api/v1/accounts": () => json([ACCOUNT]),
    "GET /api/v1/categories": () => json([]),
    "GET /api/v1/import-profiles": () => json([PROFILE]),
    "GET /api/v1/imports": () => json([]),
    [`GET /api/v1/imports/${IMPORT_ID}`]: () => json(detail()),
    [`GET /api/v1/imports/${IMPORT_ID}/rows`]: () =>
      json({ items: ROWS.slice(0, 2), next_cursor: null }),
    [NET_WORTH]: () => json(netWorth()),
    [CASH_FLOW]: () => json(cashFlow()),
    [HOLDINGS]: () => json(holdings()),
    [PERFORMANCE]: () => json(performance()),
    [REVIEW]: () => json({ items: [SUGGESTED], next_cursor: null }),
    [RECONCILIATION]: () => json(reconciliation(ACCOUNT.id, "reconciled", "2026-03-31")),
    ...extra,
  });
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(
    <App router={router} queryClient={retries ? createQueryClient() : createTestQueryClient()} />,
  );
  const count = (key: string) =>
    fetchMock.mock.calls.filter(
      ([url, init]) => `${init?.method ?? "GET"} ${(url as string).split("?")[0]}` === key,
    ).length;
  const open = async (page: string) => {
    await userEvent.click(await screen.findByRole("link", { name: page }));
    await screen.findByRole("heading", { level: 1, name: page });
  };
  return { fetchMock, router, count, open };
}

type Rendered = ReturnType<typeof renderApp>;

/** Open the three report pages, so that every report is cached once. */
async function loadReports({ open, count }: Rendered) {
  for (const page of ["Overview", "Investments", "Transactions"]) await open(page);
  await waitFor(() => {
    expect(REPORTS.map(count)).toEqual(REPORTS.map(() => 1));
  });
}

describe("the time zone of the workspace", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("decides the last day of the periods, also after it is changed in Settings", async () => {
    // At this moment the two zones are two days apart, so the browser's own day is never enough.
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-04-01T10:30:00Z") });
    let workspace = { ...WORKSPACE, timezone: "Pacific/Kiritimati" };
    const app = renderApp("/", {
      "GET /api/v1/workspace": () => json(workspace),
      "GET /api/v1/settings": () => json({ code: "x", message: "Not used.", field: null }, 500),
      "PATCH /api/v1/workspace": (init) => {
        workspace = { ...workspace, ...(JSON.parse(init.body as string) as typeof workspace) };
        return json(workspace);
      },
    });
    const lastDays = (key: string) =>
      app.fetchMock.mock.calls
        .map(([url]) => new URL(url as string, "http://localhost"))
        .filter((url) => `GET ${url.pathname}` === key)
        .map((url) => url.searchParams.get("end"));
    await waitFor(() => {
      expect(lastDays(CASH_FLOW)).toEqual(["2026-04-02"]);
    });
    await app.open("Investments");
    await waitFor(() => {
      expect(lastDays(PERFORMANCE)).toEqual(["2026-04-02"]);
    });

    await app.open("Settings");
    await userEvent.selectOptions(
      await screen.findByRole("combobox", { name: "Time zone" }),
      "Pacific/Pago_Pago",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save time zone" }));
    await screen.findByText("Time zone saved.");

    await app.open("Overview");
    await waitFor(() => {
      expect(lastDays(CASH_FLOW)).toEqual(["2026-04-02", "2026-03-31"]);
      // Net worth has no date in its request: the API's own "today" changed.
      expect(app.count(NET_WORTH)).toBe(2);
    });
    await app.open("Investments");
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
    const app = renderApp("/", {
      "GET /api/v1/imports": () => json([summary()]),
      [APPROVE]: () => json(posted, 201),
    });
    await loadReports(app);
    await app.open("Imports");
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));
    await userEvent.click(await screen.findByRole("button", { name: /Approve and post/ }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /Approv/ })).not.toBeInTheDocument();
    });
    for (const page of ["Overview", "Investments", "Transactions"]) await app.open(page);
    await waitFor(() => {
      expect(REPORTS.map(app.count)).toEqual(REPORTS.map(() => 2));
    });
  });

  it("keeps the figures on screen, with a warning, when they cannot be refreshed", async () => {
    let down = false;
    const unlessDown = (body: unknown) => () => (down ? failure("boom", 500) : json(body));
    const app = renderApp("/", {
      "GET /api/v1/imports": () => json([summary()]),
      [APPROVE]: () => json(posted, 201),
      [NET_WORTH]: unlessDown(netWorth()),
      [HOLDINGS]: unlessDown(holdings()),
      [REVIEW]: unlessDown({ items: [SUGGESTED], next_cursor: null }),
    });
    await loadReports(app);
    await app.open("Imports");
    await userEvent.click(await screen.findByRole("button", { name: "Open" }));
    down = true;
    await userEvent.click(await screen.findByRole("button", { name: /Approve and post/ }));
    await waitFor(() => {
      expect(app.count(APPROVE)).toBe(1);
    });

    await app.open("Overview");
    expect(await screen.findByText(/^Net worth could not be loaded: Synthetic/)).toHaveTextContent(
      "Net worth could not be loaded: Synthetic failure. The last data loaded is still shown.",
    );
    expect(screen.getByRole("table", { name: "Cash balances" })).toBeInTheDocument();
    await app.open("Investments");
    expect(await screen.findByText(/^Holdings could not be loaded/)).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Holdings" })).toBeInTheDocument();
    await app.open("Transactions");
    expect(await screen.findByText(/The last data loaded is still shown/)).toBeInTheDocument();
    expect(screen.getByText("SYNTHETIC GROCERY")).toBeInTheDocument();
  });

  it("reloads the review when the approval fails", async () => {
    const app = renderApp(`/imports?import=${IMPORT_ID}`, {
      [APPROVE]: () => failure("revision_conflict", 409),
    });
    await userEvent.click(await screen.findByRole("button", { name: /Approve and post/ }));
    expect(await screen.findByText(/It has been reloaded; review it again/)).toBeInTheDocument();
    expect(app.count(`GET /api/v1/imports/${IMPORT_ID}`)).toBe(2);
  });

  it.each([
    [
      "Accept",
      "POST /api/v1/transactions/review/ev-1/category",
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
      "POST /api/v1/transactions/review/apply-suggestions",
      { applied: [], skipped: 0 },
    ],
  ])("refetches the reports after “%s”", async (button, route, body) => {
    const app = renderApp("/", { [route]: () => json(body) });
    await loadReports(app);
    await userEvent.click(await screen.findByRole("button", { name: button }));
    await waitFor(() => {
      expect(app.count(REVIEW)).toBe(2);
    });
    for (const page of ["Overview", "Investments"]) await app.open(page);
    await waitFor(() => {
      expect(REPORTS.map(app.count)).toEqual(REPORTS.map(() => 2));
    });
  });
});

describe("shared lists", () => {
  it("does not hand the active accounts to a page that asks for all of them", async () => {
    const { fetchMock, open } = renderApp("/imports");
    await screen.findByRole("option", { name: /Synthetic card/ });
    await open("Transactions");
    await waitFor(() => {
      const urls = fetchMock.mock.calls
        .map(([url]) => url as string)
        .filter((url) => url.split("?")[0] === "/api/v1/accounts");
      expect(urls).toEqual(["/api/v1/accounts?status=active", "/api/v1/accounts"]);
    });
  });

  it("updates the import history when a parse job finishes", async () => {
    let state: "running" | "succeeded" = "running";
    renderApp("/imports", {
      "GET /api/v1/imports": () => {
        const current = summary({ status: state === "running" ? "uploaded" : "review_required" });
        const response = json([{ ...current, job: job({ state }) }]);
        state = "succeeded";
        return response;
      },
    });
    expect(await screen.findByText("Uploaded", { selector: ".badge" })).toBeInTheDocument();
    expect(await screen.findByText("Review required", {}, { timeout: 4000 })).toBeInTheDocument();
  });
});

describe("temporary API failures", () => {
  it("are retried for the reports too", async () => {
    let failed = false;
    renderApp(
      "/",
      {
        [NET_WORTH]: () => {
          if (failed) return json(netWorth());
          failed = true;
          return failure("unavailable", 503);
        },
      },
      true,
    );
    expect(
      await screen.findByText(/Ledger sign: debts are negative/, {}, { timeout: 4000 }),
    ).toBeInTheDocument();
  });
});
