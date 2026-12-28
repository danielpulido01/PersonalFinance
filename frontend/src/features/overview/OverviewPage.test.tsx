import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CurrencySwitch } from "../../shared/ui/CurrencySwitch";
import { HEALTH, json, stubApi, type Handler } from "../../test/fetchStub";
import { createTestQueryClient } from "../../test/queryClient";
import { buildAlerts } from "./alerts";
import {
  ACCOUNTS,
  CARD_ID,
  CHECKING_ID,
  SAVINGS_ID,
  SUSPENSE_ID,
  cashFlow,
  netWorth,
  nwItem,
  partialNetWorth,
  reconciliation,
  total,
} from "./fixtures";
import { WORKSPACE } from "../../test/fixtures";
import { defaultRange, monthsBetween } from "./format";
import { formatPercent } from "../../shared/format/money";
import { isIsoDate } from "../../shared/format/dates";
import { accountLabels, describeMissing } from "./missing";
import { OverviewPage } from "./OverviewPage";
import { trendRows } from "./trend";

// All data is SYNTHETIC. fetch is stubbed per route; no network is used.

const RANGE = "start=2026-01-01&end=2026-03-31";

function renderPage(path = `/?${RANGE}`) {
  const router = createMemoryRouter(
    [
      {
        path: "/",
        element: (
          <>
            <CurrencySwitch />
            <OverviewPage />
          </>
        ),
      },
    ],
    { initialEntries: [path] },
  );
  render(
    <QueryClientProvider client={createTestQueryClient()}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

function handlers(extra: Record<string, Handler> = {}): Record<string, Handler> {
  return {
    "GET /api/v1/workspace": () => json(WORKSPACE),
    "GET /api/v1/health": () => json(HEALTH),
    "GET /api/v1/accounts": () => json(ACCOUNTS),
    "GET /api/v1/finance/net-worth": () => json(netWorth()),
    "GET /api/v1/finance/cash-flow": () => json(cashFlow()),
    [`GET /api/v1/accounts/${CHECKING_ID}/reconciliation`]: () =>
      json(reconciliation(CHECKING_ID, "reconciled", "2026-03-31")),
    [`GET /api/v1/accounts/${SAVINGS_ID}/reconciliation`]: () =>
      json(reconciliation(SAVINGS_ID, "reconciled", "2026-03-31")),
    [`GET /api/v1/accounts/${CARD_ID}/reconciliation`]: () =>
      json(reconciliation(CARD_ID, "reconciled", "2026-03-20")),
    ...extra,
  };
}

function urlsFor(fetchMock: ReturnType<typeof stubApi>, path: string): URL[] {
  return fetchMock.mock.calls
    .map(([input]) => {
      const raw = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      return new URL(raw, "http://localhost");
    })
    .filter((u) => u.pathname === `/api/v1${path}`);
}

function card(name: RegExp | string) {
  return screen.getByRole("heading", { level: 2, name }).closest("section") as HTMLElement;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("OverviewPage", () => {
  it("shows a complete net worth, savings rate, balances with source dates", async () => {
    const fetchMock = stubApi(handlers());
    renderPage();
    const nw = (await screen.findByRole("heading", { level: 2, name: /^Net worth/ })).closest(
      "section",
    ) as HTMLElement;
    await within(nw).findByText("1,250.00 USD");
    expect(nw).toHaveAttribute("data-status", "complete");
    expect(within(nw).queryByText("Partial")).not.toBeInTheDocument();

    expect(within(card("Savings rate")).getByText("39.5%")).toBeInTheDocument();

    const balances = card("Balances by account");
    const cash = within(balances).getByRole("table", { name: "Cash balances" });
    expect(within(cash).getByText("Synthetic checking")).toBeInTheDocument();
    expect(
      within(cash).getByText(/last posting 2026-03-28 · opening 2026-01-01/),
    ).toBeInTheDocument();
    const debts = within(balances).getByRole("table", { name: "Debts" });
    expect(within(debts).getAllByText("-250.00 USD")).toHaveLength(2);
    expect(await within(debts).findByText("Reconciled")).toHaveClass("recon-reconciled");

    // Defaults to the workspace home currency once it is known.
    await waitFor(() => {
      expect(urlsFor(fetchMock, "/finance/net-worth").at(-1)?.searchParams.get("currency")).toBe(
        "USD",
      );
    });
    expect(screen.getByRole("button", { name: "USD" })).toHaveAttribute("aria-pressed", "true");
    expect(
      await screen.findByText("No data-quality issues found in the loaded reports."),
    ).toBeInTheDocument();
  });

  it("labels a partial net worth and never renders the missing value as zero", async () => {
    stubApi(handlers({ "GET /api/v1/finance/net-worth": () => json(partialNetWorth()) }));
    renderPage();
    const heading = await screen.findByRole("heading", { level: 2, name: /^Net worth/ });
    const nw = heading.closest("section") as HTMLElement;
    await within(nw).findByText("1,250.00 USD");
    expect(nw).toHaveAttribute("data-status", "partial");
    expect(nw).toHaveClass("card-partial");
    expect(nw).not.toHaveClass("card-complete");
    expect(within(heading).getByText("Partial")).toBeInTheDocument();
    expect(within(nw).getByText(/not a complete net worth/)).toBeInTheDocument();
    expect(
      within(nw).getByText(
        /FX rate: No FX rate · Synthetic CRC savings · CRC\/USD · as of 2026-03-31/,
      ),
    ).toBeInTheDocument();

    const cash = within(card("Balances by account")).getByRole("table", { name: "Cash balances" });
    const row = within(cash).getByText("Synthetic CRC savings").closest("tr") as HTMLElement;
    expect(within(row).getByText("250,000.00 CRC")).toBeInTheDocument();
    expect(within(row).getByLabelText("Missing value")).toHaveTextContent("—");
    expect(within(row).getAllByText("No FX rate").length).toBeGreaterThan(0);
    expect(within(row).queryByText(/^0(\.00)? USD$/)).not.toBeInTheDocument();
    expect(within(row).getByText("(not in total)")).toBeInTheDocument();

    const alerts = card("Data quality");
    expect(
      within(alerts).getByText(/Missing FX rates \(1 item excluded from totals\)/),
    ).toBeInTheDocument();
  });

  it("renders an unknown net worth as a dash with its reason", async () => {
    const report = partialNetWorth();
    report.totals.net_worth = total(null, "partial", "input_unknown");
    stubApi(handlers({ "GET /api/v1/finance/net-worth": () => json(report) }));
    renderPage();
    const nw = (await screen.findByRole("heading", { level: 2, name: /^Net worth/ })).closest(
      "section",
    ) as HTMLElement;
    const headline = await waitFor(() => {
      const el = nw.querySelector(".headline-value");
      if (!el?.textContent) throw new Error("not rendered");
      return el as HTMLElement;
    });
    expect(headline).toHaveTextContent("—");
    expect(headline).toHaveTextContent("Input unknown");
    expect(headline).not.toHaveTextContent(/\b0\.00\b/);
  });

  it("switches the report currency via the URL without touching localStorage", async () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const fetchMock = stubApi(
      handlers({
        "GET /api/v1/finance/net-worth": () => {
          const last = urlsFor(fetchMock, "/finance/net-worth").at(-1);
          const ccy = last?.searchParams.get("currency") ?? "USD";
          return json(
            netWorth({
              report_currency: ccy,
              totals: {
                ...netWorth().totals,
                net_worth: total(ccy === "CRC" ? "625000.00" : "1250.00"),
              },
            }),
          );
        },
      }),
    );
    const router = renderPage();
    const nw = (await screen.findByRole("heading", { level: 2, name: /^Net worth/ })).closest(
      "section",
    ) as HTMLElement;
    await within(nw).findByText("1,250.00 USD");

    await userEvent.click(screen.getByRole("button", { name: "CRC" }));
    await within(nw).findByText("625,000.00 CRC");
    expect(screen.getByRole("button", { name: "CRC" })).toHaveAttribute("aria-pressed", "true");
    expect(router.state.location.search).toContain("currency=CRC");
    expect(urlsFor(fetchMock, "/finance/cash-flow").at(-1)?.searchParams.get("currency")).toBe(
      "CRC",
    );
    expect(setItem).not.toHaveBeenCalled();
  });

  it("uses the currency from the URL before the workspace default", async () => {
    const fetchMock = stubApi(handlers());
    renderPage(`/?${RANGE}&currency=CRC`);
    await waitFor(() => {
      expect(urlsFor(fetchMock, "/finance/net-worth").length).toBeGreaterThan(0);
    });
    for (const u of urlsFor(fetchMock, "/finance/net-worth")) {
      expect(u.searchParams.get("currency")).toBe("CRC");
    }
  });

  it("filters the trend by date range and shows months without postings as gaps", async () => {
    const fetchMock = stubApi(handlers());
    const router = renderPage();
    const trend = (
      await screen.findByRole("heading", { level: 2, name: "Monthly cash flow" })
    ).closest("section") as HTMLElement;
    const table = await within(trend).findByRole("table");
    const feb = within(table)
      .getByRole("rowheader", { name: "2026-02" })
      .closest("tr") as HTMLElement;
    expect(within(feb).getByText("No postings")).toBeInTheDocument();
    expect(within(feb).getByLabelText("Missing value")).toHaveTextContent("—");
    expect(within(feb).queryByText(/0\.00/)).not.toBeInTheDocument();
    const jan = within(table)
      .getByRole("rowheader", { name: "2026-01" })
      .closest("tr") as HTMLElement;
    expect(within(jan).getByText("3,000.00 USD")).toBeInTheDocument();

    const first = urlsFor(fetchMock, "/finance/cash-flow").at(-1);
    expect(first?.searchParams.get("start")).toBe("2026-01-01");
    expect(first?.searchParams.get("end")).toBe("2026-03-31");

    fireEvent.change(within(trend).getByLabelText("From"), { target: { value: "2026-02-01" } });
    await waitFor(() => {
      expect(urlsFor(fetchMock, "/finance/cash-flow").at(-1)?.searchParams.get("start")).toBe(
        "2026-02-01",
      );
    });
    expect(router.state.location.search).toContain("start=2026-02-01");

    await userEvent.click(within(trend).getByRole("button", { name: "YTD" }));
    await waitFor(() => {
      const last = urlsFor(fetchMock, "/finance/cash-flow").at(-1);
      expect(last?.searchParams.get("start")).toMatch(/^\d{4}-01-01$/);
    });
  });

  it("rejects a start date after the end date without requesting", async () => {
    const fetchMock = stubApi(handlers());
    renderPage("/?start=2026-04-01&end=2026-03-01");
    expect(
      await screen.findByText("The start date must not be after the end date."),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(card("Savings rate")).toHaveTextContent(
      /^Savings rateChoose a start date on or before the end date\.$/,
    );
    expect(urlsFor(fetchMock, "/finance/cash-flow")).toHaveLength(0);
  });

  it("accepts one day as a range and has its own labels and presets", async () => {
    const fetchMock = stubApi(handlers());
    const router = renderPage("/?start=2026-03-31&end=2026-03-31&currency=CRC");
    await waitFor(() => {
      expect(urlsFor(fetchMock, "/finance/cash-flow")).toHaveLength(1);
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByLabelText("To")).toHaveValue("2026-03-31");
    const presets = within(screen.getByRole("group", { name: "Range presets" }));
    expect(presets.getAllByRole("button").map((b) => b.textContent)).toEqual([
      "3M",
      "6M",
      "12M",
      "YTD",
    ]);
    await userEvent.click(presets.getByRole("button", { name: "YTD" }));
    const params = new URLSearchParams(router.state.location.search);
    expect(params.get("start")).toMatch(/^\d{4}-01-01$/);
    expect(params.get("currency")).toBe("CRC");
  });

  it("shows N/A for a savings rate when income is zero or negative", async () => {
    const report = cashFlow();
    report.totals.savings_rate = total(null, "not_applicable", "eligible_income_not_positive");
    report.totals.eligible_income = total("0");
    stubApi(handlers({ "GET /api/v1/finance/cash-flow": () => json(report) }));
    renderPage();
    const sr = (await screen.findByRole("heading", { level: 2, name: "Savings rate" })).closest(
      "section",
    ) as HTMLElement;
    expect(await within(sr).findByText("Income zero or negative")).toBeInTheDocument();
    expect(sr.querySelector(".headline-value")).toHaveTextContent("N/A");
  });

  it("shows stale FX, suspense and unreconciled-account alerts", async () => {
    const cf = cashFlow({
      status: "partial",
      missing_inputs: [
        {
          kind: "fx_rate",
          reason: "stale",
          currency_pair: "CRC/USD",
          date: "2026-03-10",
          rate_date: "2026-02-20",
          count: 2,
        },
        {
          kind: "classification",
          reason: "suspense_unreconciled",
          account_id: SUSPENSE_ID,
          count: 3,
        },
      ],
    });
    const nw = netWorth({
      status: "partial",
      items: [
        ...netWorth().items,
        nwItem({
          account_id: SUSPENSE_ID,
          account_label: "Synthetic suspense",
          account_subtype: "suspense",
          section: "unreconciled",
          quality: "unreconciled",
          reason: "suspense_unreconciled",
        }),
      ],
    });
    stubApi(
      handlers({
        "GET /api/v1/finance/cash-flow": () => json(cf),
        "GET /api/v1/finance/net-worth": () => json(nw),
        [`GET /api/v1/accounts/${CARD_ID}/reconciliation`]: () =>
          json(reconciliation(CARD_ID, "discrepancy", "2026-01-31")),
      }),
    );
    renderPage();
    const dq = (await screen.findByRole("heading", { level: 2, name: "Data quality" })).closest(
      "section",
    ) as HTMLElement;
    expect(await within(dq).findByText(/Stale FX rates in use/)).toBeInTheDocument();
    expect(within(dq).getByText("CRC/USD (cash flow): latest rate 2026-02-20")).toBeInTheDocument();
    expect(within(dq).getByText(/Unclassified suspense items/)).toBeInTheDocument();
    expect(within(dq).getByText("Synthetic suspense: 3 unreconciled item(s)")).toBeInTheDocument();
    expect(
      await within(dq).findByText(/do not reconcile with their statements/),
    ).toBeInTheDocument();
    expect(within(dq).getByText("Synthetic card: last reconciled 2026-01-31")).toBeInTheDocument();
    const trend = card("Monthly cash flow");
    expect(within(trend).getByText("Partial")).toBeInTheDocument();
  });

  it("shows error and empty states", async () => {
    stubApi(
      handlers({
        "GET /api/v1/finance/net-worth": () =>
          json({ code: "boom", message: "Synthetic failure.", field: null, request_id: null }, 500),
        "GET /api/v1/finance/cash-flow": () => json(cashFlow({ items: [], monthly: [] })),
      }),
    );
    renderPage();
    expect(
      await screen.findByText(/Net worth could not be loaded: Synthetic failure\./),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("No income or spending recorded between these dates."),
    ).toBeInTheDocument();
  });

  it("shows loading skeletons while reports load", async () => {
    stubApi(
      handlers({
        "GET /api/v1/finance/net-worth": () => new Promise<Response>(() => undefined),
        "GET /api/v1/finance/cash-flow": () => new Promise<Response>(() => undefined),
      }),
    );
    renderPage();
    expect(await screen.findByRole("status", { name: "Loading net worth" })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Loading cash flow" })).toBeInTheDocument();
  });
});

describe("overview helpers", () => {
  it("formats ratios as percentages without floats", () => {
    expect(formatPercent("0.3950")).toBe("39.5%");
    expect(formatPercent("-0.5")).toBe("-50%");
    expect(formatPercent("1.0000")).toBe("100%");
    expect(formatPercent("0.0001")).toBe("0.01%");
    expect(formatPercent("12.3456")).toBe("1,234.56%");
  });

  it("lists months and validates dates", () => {
    expect(monthsBetween("2025-11-15", "2026-02-01")).toEqual([
      "2025-11",
      "2025-12",
      "2026-01",
      "2026-02",
    ]);
    expect(isIsoDate("2026-02-30")).toBe(false);
    expect(isIsoDate("2026-02-28")).toBe(true);
    expect(defaultRange(new Date(2026, 2, 15))).toEqual({ start: "2025-04-01", end: "2026-03-15" });
  });

  it("keeps months without postings and unknown totals as null, never zero", () => {
    const report = cashFlow();
    const mar = report.monthly[1];
    if (!mar) throw new Error("fixture");
    mar.totals.consumption = total(null, "partial", "input_unknown");
    const rows = trendRows(report);
    expect(rows.map((r) => r.month)).toEqual(["2026-01", "2026-02", "2026-03"]);
    expect(rows[1]?.hasData).toBe(false);
    expect(rows[1]?.plot.eligible_income).toBeNull();
    expect(rows[2]?.plot.consumption).toBeNull();
    expect(rows[2]?.plot.eligible_income).toBe(3000);
  });

  it("tells a stale price from a stale FX rate and from a missing price", () => {
    const market = { kind: "market_value", account_id: CHECKING_ID, date: "2026-03-31", count: 1 };
    const stale = {
      ...market,
      reason: "stale_price",
      symbol: "SYN-A",
      price_date: "2026-03-02",
    };
    const unpriced = { ...market, reason: "price_missing", symbol: "SYN-B" };
    const report = netWorth({ status: "partial", missing_inputs: [stale, unpriced] });
    const alerts = buildAlerts(undefined, report, []);
    expect(alerts.map((a) => [a.id, a.details])).toEqual([
      ["stale-price", ["SYN-A (Synthetic checking): latest price 2026-03-02"]],
      ["market-value", ["SYN-B (Synthetic checking)"]],
    ]);
    expect(describeMissing(stale, accountLabels(report))).toBe(
      "Market value: Stale price · Synthetic checking · SYN-A · as of 2026-03-31 · latest price 2026-03-02",
    );
  });

  it("builds no alerts for clean reports", () => {
    expect(buildAlerts(cashFlow(), netWorth(), [])).toEqual([]);
  });
});
