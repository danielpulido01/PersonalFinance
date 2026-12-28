import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse, type HttpHandler } from "msw/http";
import { describe, expect, it } from "vitest";
import { renderRoute } from "../../test/render";
import { apiError, mockApi, queriesTo } from "../../test/server";
import type { CategoryRead, LineageRead, ReviewItem, ReviewPage } from "./api";
import { ACCOUNT_ID as ACCOUNT, GROCERIES, reviewItem as item } from "./fixtures";
import { TransactionsPage } from "./TransactionsPage";

// All data below is SYNTHETIC (fictional merchants, accounts and amounts).

const DINING = "22222222-2222-4222-8222-222222222222";

const CATEGORIES: CategoryRead[] = [
  {
    id: DINING,
    parent_id: null,
    name: "Dining",
    path: "Living / Dining",
    flow_group: "consumption",
    active: true,
  },
  {
    id: GROCERIES,
    parent_id: null,
    name: "Groceries",
    path: "Living / Groceries",
    flow_group: "consumption",
    active: true,
  },
];

const MANUAL = item({
  event_id: "ev-2",
  entry_id: "entry-2",
  description: "DEMO CAFE",
  category_id: DINING,
  category_path: "Living / Dining",
  flow_group: "consumption",
  review_status: "manual",
  feedback_method: "manual",
  suggestion: null,
  transfer_status: "proposed",
});

const LINEAGE: LineageRead = {
  event_id: "ev-1",
  source_namespace: "statement",
  external_id: "TXN-SYN-0001",
  occurrence: 1,
  booked_date: "2026-04-02",
  account_id: ACCOUNT,
  account_label: "Synthetic card",
  import_batch_id: "batch-1",
  import_status: "posted",
  import_created_at: "2026-04-03T00:00:00Z",
  source_type: "card_statement",
  source_imported_at: "2026-04-03T00:00:00Z",
  staged_row_id: "row-1",
  row_number: 2,
  staged_row_status: "posted",
  entries: [
    {
      entry_id: "entry-1",
      type: "standard",
      status: "posted",
      effective_date: "2026-04-02",
      reversal_of: null,
      active: true,
      posted_at: "2026-04-03T00:00:00Z",
    },
  ],
  feedback: [
    {
      id: "fb-1",
      proposed_category: GROCERIES,
      user_category: DINING,
      method: "manual",
      model_version: "rule:rule-1:v2",
      reviewed_at: "2026-04-03T00:00:00Z",
    },
  ],
};

/** Render the page over an API whose review list is `list()`; `extra` handlers win. */
function renderPage(list: () => ReviewItem[], ...extra: HttpHandler[]) {
  mockApi(
    ...extra,
    http.get("/api/v1/transactions/review", () =>
      HttpResponse.json<ReviewPage>({ items: list(), next_cursor: null }),
    ),
    http.get("/api/v1/categories", () => HttpResponse.json(CATEGORIES)),
    http.get("/api/v1/accounts", () =>
      HttpResponse.json([
        {
          id: ACCOUNT,
          label: "Synthetic card",
          institution_alias: null,
          type: "liability",
          subtype: "credit_card",
          currency: "USD",
          status: "active",
          created_at: "2026-01-01T00:00:00Z",
        },
      ]),
    ),
  );
  renderRoute(<TransactionsPage />);
}

describe("TransactionsPage", () => {
  it("lists transactions with category, suggestion reason and status", async () => {
    renderPage(() => [item({}), MANUAL]);
    const table = await screen.findByRole("table", { name: "Transactions for review" });
    const [, first, second] = within(table).getAllByRole("row");
    if (!first || !second) throw new Error("expected two data rows");
    expect(
      within(first).getByText('Rule "Synthetic grocer" (v2, priority 10) matched "GROCERY"'),
    ).toBeInTheDocument();
    expect(within(first).getByText("-84.17 USD")).toBeInTheDocument();
    expect(within(first).getByText("Uncategorized")).toBeInTheDocument();
    expect(within(first).getByRole("button", { name: "Accept" })).toBeInTheDocument();
    expect(within(second).getByText("Manual")).toBeInTheDocument();
    expect(within(second).getByText("Transfer proposed")).toBeInTheDocument();
    expect(within(second).queryByRole("button", { name: "Accept" })).toBeNull();
  });

  it("shows amounts like the other pages", async () => {
    renderPage(() => [
      item({ event_id: "ev-1", amount: "-72.3" }),
      item({ event_id: "ev-2", amount: "10.23456" }),
      item({ event_id: "ev-3", amount: null }),
    ]);
    expect(await screen.findByText("-72.30 USD")).toHaveClass("amount-negative");
    expect(screen.getByText("10.23 USD")).toHaveAttribute("title", "Exact: 10.23456 USD");
    expect(screen.getByText("Input unknown")).toBeInTheDocument();
  });

  it("sends filters to the API", async () => {
    renderPage(() => [item({})]);
    await screen.findByRole("table");
    const user = userEvent.setup();
    const form = screen.getByRole("form", { name: "Transaction filters" });
    await user.type(within(form).getByLabelText("From"), "2026-04-01");
    await user.selectOptions(within(form).getByLabelText("Account"), ACCOUNT);
    await user.click(within(form).getByLabelText("Uncategorized only"));
    await user.click(within(form).getByRole("button", { name: "Apply filters" }));
    await waitFor(() => {
      const last = queriesTo("GET /api/v1/transactions/review").at(-1);
      expect(last?.get("start_date")).toBe("2026-04-01");
      expect(last?.get("account_id")).toBe(ACCOUNT);
      expect(last?.get("uncategorized")).toBe("true");
    });
  });

  it("adds the next page to the list until there is none", async () => {
    renderPage(
      () => [],
      http.get("/api/v1/transactions/review", ({ request }) => {
        const second = new URL(request.url).searchParams.get("cursor") === "PAGE2";
        return HttpResponse.json(
          second
            ? { items: [item({ event_id: "ev-2", description: "SECOND" })], next_cursor: null }
            : { items: [item({ description: "FIRST" })], next_cursor: "PAGE2" },
        );
      }),
    );
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("SECOND")).toBeInTheDocument();
    expect(screen.getByText("FIRST")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
    expect(queriesTo("GET /api/v1/transactions/review").map(String)).toEqual(["", "cursor=PAGE2"]);
  });

  it("accepts a suggestion and overrides with the expected entry id", async () => {
    const posted: unknown[] = [];
    renderPage(
      () => [item({})],
      http.post("/api/v1/transactions/review/ev-1/category", async ({ request }) => {
        posted.push(await request.json());
        return HttpResponse.json({
          event_id: "ev-1",
          entry_id: "entry-9",
          previous_entry_id: "entry-1",
          category_id: GROCERIES,
          method: "rule_accepted",
          changed: true,
        });
      }),
    );
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Accept" }));
    await waitFor(() => {
      expect(posted).toEqual([{ category_id: GROCERIES, expected_entry_id: "entry-1" }]);
    });
    await user.selectOptions(
      screen.getByLabelText("Override category for SYNTHETIC GROCERY #12"),
      DINING,
    );
    await user.click(screen.getByRole("button", { name: "Set" }));
    await waitFor(() => {
      expect(posted).toHaveLength(2);
    });
    expect(posted[1]).toEqual({ category_id: DINING, expected_entry_id: "entry-1" });
  });

  it.each<[string, Partial<ReviewItem>]>([
    ["part of a confirmed transfer", { transfer_status: "confirmed" }],
    ["split over several legs, with a suggestion", { suggestion: item({}).suggestion }],
    ["that keeps an earlier category", { category_path: "Living / Dining", category_id: DINING }],
  ])("offers no category for a transaction %s", async (_, overrides) => {
    const locked = item({
      suggestion: null,
      review_status: overrides.category_id ? "categorized" : "not_categorizable",
      can_categorize: false,
      cannot_categorize_reason: "Synthetic reason why it is locked.",
      ...overrides,
    });
    renderPage(() => [locked]);
    expect(await screen.findByText("Synthetic reason why it is locked.")).toBeInTheDocument();
    expect(screen.queryByLabelText(/Override category/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Set" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    for (const label of ["Needs review", "Suggested", "Uncategorized", "No rule matched"]) {
      expect(screen.queryByText(label)).toBeNull();
    }
    expect(
      screen.getByText(overrides.category_id ? "Living / Dining" : "No category", {
        selector: "td, .muted",
      }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Lineage" })).toBeInTheDocument();
  });

  it("reloads the list when a change is refused, so that trying again can work", async () => {
    const sent: unknown[] = [];
    let entry = "entry-1";
    renderPage(
      () => [item({ entry_id: entry })],
      http.post("/api/v1/transactions/review/ev-1/category", async ({ request }) => {
        sent.push(((await request.json()) as { expected_entry_id: string }).expected_entry_id);
        entry = "entry-2"; // changed elsewhere since the list was loaded
        return apiError(409, "revision_conflict", "Synthetic.");
      }),
    );
    await userEvent.click(await screen.findByRole("button", { name: "Accept" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This transaction changed. The list was reloaded; check it and try again.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Accept" }));
    await waitFor(() => {
      expect(sent).toEqual(["entry-1", "entry-2"]);
    });
  });

  it("shows the source lineage drawer", async () => {
    renderPage(
      () => [item({})],
      http.get("/api/v1/transactions/review/ev-1/lineage", () => HttpResponse.json(LINEAGE)),
    );
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Lineage" }));
    const drawer = await screen.findByRole("dialog", { name: "Source lineage" });
    expect(await within(drawer).findByText(/batch-1/)).toBeInTheDocument();
    expect(
      within(drawer).getByText("manual: Living / Dining (suggested Living / Groceries)"),
    ).toBeInTheDocument();
    await user.click(within(drawer).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();

    // Escape reaches a modal dialog as a "cancel" event.
    await user.click(screen.getByRole("button", { name: "Lineage" }));
    fireEvent(await screen.findByRole("dialog"), new Event("cancel", { cancelable: true }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows an empty state", async () => {
    renderPage(() => []);
    expect(await screen.findByText(/No transactions match these filters/)).toBeInTheDocument();
  });
});
