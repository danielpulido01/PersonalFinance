import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse, type HttpHandler } from "msw/http";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CurrencySwitch } from "../../shared/ui/CurrencySwitch";
import { WORKSPACE } from "../../test/fixtures";
import { renderRoute } from "../../test/render";
import { apiError, mockApi, queriesTo } from "../../test/server";
import {
  CASH_CRC,
  CASH_USD,
  SEC_B_EUR,
  holding,
  holdings,
  partialHoldings,
  partialPerformance,
  staleHoldings,
  performance,
} from "./fixtures";
import {
  cashByCurrency,
  growthPoints,
  holdingBadges,
  periodPresets,
  portfolioReason,
} from "./format";
import { InvestmentsPage } from "./InvestmentsPage";
import { GrowthTooltip } from "./PerformanceCard";

// All data is SYNTHETIC; no network is used.

const PERIOD = "start=2025-12-31&end=2026-03-31";

function renderPage(at = `/?${PERIOD}`) {
  return renderRoute(
    <>
      <CurrencySwitch />
      <InvestmentsPage />
    </>,
    at,
  );
}

/** An API with a complete portfolio; `extra` handlers win. */
function mockPage(...extra: HttpHandler[]) {
  mockApi(
    ...extra,
    http.get("/api/v1/workspace", () => HttpResponse.json(WORKSPACE)),
    http.get("/api/v1/portfolio/holdings", () => HttpResponse.json(holdings())),
    http.get("/api/v1/portfolio/performance", () => HttpResponse.json(performance())),
  );
}

const HOLDINGS = "GET /api/v1/portfolio/holdings";
const PERFORMANCE = "GET /api/v1/portfolio/performance";

function card(name: RegExp | string) {
  return screen.getByRole("heading", { level: 2, name }).closest("section") as HTMLElement;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("InvestmentsPage", () => {
  it("shows holdings with dated, sourced prices, FX dates, values and quality badges", async () => {
    mockPage();
    renderPage();
    const table = await screen.findByRole("table", { name: "Holdings" });
    const rowA = within(table).getByText("SYNA").closest("tr") as HTMLElement;
    expect(within(rowA).getByText("10")).toBeInTheDocument();
    expect(within(rowA).getByText("50.00 USD")).toBeInTheDocument();
    expect(within(rowA).getByText(/2026-03-31 · synthetic_csv/)).toBeInTheDocument();
    expect(within(rowA).getByText("Same currency")).toBeInTheDocument();
    expect(within(rowA).getByText("500.00 USD")).toBeInTheDocument();
    expect(within(rowA).getByText("OK")).toBeInTheDocument();

    const rowB = within(table).getByText("SYNB").closest("tr") as HTMLElement;
    expect(within(rowB).getByText("25.00 EUR")).toBeInTheDocument();
    expect(within(rowB).getByText(/2026-03-30 · broker snapshot \(1d old\)/)).toBeInTheDocument();
    expect(within(rowB).getByText("2026-03-31 · synthetic_ecb")).toBeInTheDocument();
    expect(within(rowB).getByText("110.00 USD")).toBeInTheDocument();
    expect(within(rowB).getByText("Snapshot price")).toBeInTheDocument();
    expect(within(rowB).getByText("Snapshot quantity")).toBeInTheDocument();
    // Cash lines are not in the holdings table: they appear once, per currency.
    expect(within(table).queryByText(/cash/i)).not.toBeInTheDocument();
  });

  it("shows broker cash per currency with native balance, report value and FX date", async () => {
    mockPage();
    renderPage();
    const cash = await screen.findByRole("table", { name: "Cash by currency" });
    const crc = within(cash).getByRole("rowheader", { name: "CRC" }).closest("tr") as HTMLElement;
    expect(within(crc).getByText("50,000.00 CRC")).toBeInTheDocument();
    expect(within(crc).getByText("100.00 USD")).toBeInTheDocument();
    expect(within(crc).getByText("2026-03-31")).toBeInTheDocument();
    const usd = within(cash).getByRole("rowheader", { name: "USD" }).closest("tr") as HTMLElement;
    expect(within(usd).getAllByText("390.00 USD")).toHaveLength(2);
  });

  it("shows a complete portfolio value, net flows vs gain and allocation with coverage labels", async () => {
    mockPage();
    renderPage();
    const value = (
      await screen.findByRole("heading", { level: 2, name: "Portfolio value" })
    ).closest("section") as HTMLElement;
    await within(value).findByText("1,100.00 USD");
    expect(value).toHaveClass("card-complete");
    expect(within(value).getByText("Complete coverage")).toBeInTheDocument();
    expect(within(value).getByText(/4 of 4 lines valued/)).toBeInTheDocument();

    const flows = within(await screen.findByRole("table", { name: "Net flows versus gain" }));
    expect(
      flows.getByRole("rowheader", { name: "Net external flows" }).closest("tr"),
    ).toHaveTextContent("200.00 USD");
    expect(flows.getByRole("rowheader", { name: "Contributions" }).closest("tr")).toHaveTextContent(
      "250.00 USD",
    );
    expect(flows.getByRole("rowheader", { name: "Withdrawals" }).closest("tr")).toHaveTextContent(
      "-50.00 USD",
    );
    expect(flows.getByRole("rowheader", { name: "Absolute gain" }).closest("tr")).toHaveTextContent(
      "100.00 USD",
    );
    expect(flows.getByRole("rowheader", { name: /Start value/ }).closest("tr")).toHaveTextContent(
      "800.00 USD",
    );

    const alloc = card("Allocation");
    expect(within(alloc).getByText("Complete coverage")).toBeInTheDocument();
    expect(
      within(alloc).getByRole("figure", { name: "Allocation by holding" }),
    ).toBeInTheDocument();
    const allocTable = within(alloc).getByRole("table", { name: "Allocation" });
    expect(
      within(allocTable).getByRole("rowheader", { name: "SYNA" }).closest("tr"),
    ).toHaveTextContent("45.45454545%");
    expect(
      within(allocTable).getByRole("rowheader", { name: "Cash (CRC)" }).closest("tr"),
    ).toHaveTextContent("9.09090909%");
  });

  it("charts exact TWR only, labels the method and shows FIFO P&L", async () => {
    mockPage();
    renderPage();
    const perf = (await screen.findByRole("heading", { level: 2, name: "Performance" })).closest(
      "section",
    ) as HTMLElement;
    expect(await within(perf).findByTestId("twr-value")).toHaveTextContent("10%");
    expect(within(perf).getByText("Method: TWR")).toBeInTheDocument();
    expect(within(perf).getByTestId("dietz-value")).toHaveTextContent("10.7%");
    expect(within(perf).getByText("Approximation")).toBeInTheDocument();
    expect(
      within(perf).getByRole("figure", { name: "Cumulative time-weighted return" }),
    ).toBeInTheDocument();
    expect(
      within(perf).getByText(/Time-weighted return \(exact, end-of-day flows\)/),
    ).toBeInTheDocument();
    expect(within(perf).getByRole("table", { name: "TWR sub-periods" })).toBeInTheDocument();

    const pnl = card(/Realized and unrealized/);
    expect(within(pnl).getByTestId("realized-value")).toHaveTextContent("15.00 USD");
    expect(within(pnl).getByTestId("unrealized-value")).toHaveTextContent("130.00 USD");
    expect(within(pnl).getByText(/not tax reporting/)).toBeInTheDocument();
    const disposals = within(pnl).getByRole("table", { name: "Realized disposals" });
    expect(within(disposals).getByText("SYNA")).toBeInTheDocument();
  });

  it("labels partial coverage, explains N/A and draws no performance chart", async () => {
    mockPage(
      http.get("/api/v1/portfolio/holdings", () => HttpResponse.json(partialHoldings())),
      http.get("/api/v1/portfolio/performance", () => HttpResponse.json(partialPerformance())),
    );
    renderPage();
    const value = (
      await screen.findByRole("heading", { level: 2, name: "Portfolio value" })
    ).closest("section") as HTMLElement;
    await within(value).findByText("990.00 USD");
    expect(value).toHaveClass("card-partial");
    expect(value).not.toHaveClass("card-complete");
    expect(within(value).getByText("Partial")).toBeInTheDocument();
    expect(within(value).getByText("Partial coverage")).toBeInTheDocument();
    expect(within(value).getByText(/3 of 4 lines valued/)).toBeInTheDocument();
    expect(within(value).getByText(/known values only; not a complete/)).toBeInTheDocument();
    expect(within(value).getByText(/Price: No observation · SYNB/)).toBeInTheDocument();

    const rowB = within(screen.getByRole("table", { name: "Holdings" }))
      .getByText("SYNB")
      .closest("tr") as HTMLElement;
    expect(within(rowB).getByText("Missing value")).toBeInTheDocument();
    expect(within(rowB).getAllByLabelText("Missing value").length).toBeGreaterThan(0);
    expect(rowB).not.toHaveTextContent("0.00 USD");

    const flows = within(await screen.findByRole("table", { name: "Net flows versus gain" }));
    const gain = flows
      .getByRole("rowheader", { name: "Absolute gain" })
      .closest("tr") as HTMLElement;
    expect(gain).toHaveTextContent("N/A");
    expect(gain).toHaveTextContent("End value incomplete");
    expect(flows.getByRole("rowheader", { name: /End value/ }).closest("tr")).toHaveTextContent(
      /known 990.00 USD/,
    );

    const perf = card("Performance");
    expect(within(perf).getByTestId("twr-value")).toHaveTextContent(
      /N\/A.*No complete valuation on a flow date/,
    );
    expect(
      within(perf).getByText(/Missing complete valuations on: 2026-02-15/),
    ).toBeInTheDocument();
    expect(within(perf).queryByRole("figure")).not.toBeInTheDocument();
    expect(within(perf).getByRole("note")).toHaveTextContent(/No performance chart/);

    const alloc = card("Allocation");
    expect(within(alloc).getByText("Partial coverage")).toBeInTheDocument();
    expect(
      within(within(alloc).getByRole("list", { name: "Excluded from allocation" })).getByText(
        /No market value/,
      ),
    ).toBeInTheDocument();

    const pnl = card(/Realized and unrealized/);
    expect(within(pnl).getByTestId("unrealized-value")).toHaveTextContent(
      /N\/A.*Unknown lot basis/,
    );
    const synb = within(within(pnl).getByRole("table", { name: "Unrealized by position" }))
      .getByText("SYNB")
      .closest("tr") as HTMLElement;
    expect(within(synb).getAllByText("Opening lot not in imported history")).toHaveLength(2);
  });

  it.each([
    [["price_stale"], "uses old prices"],
    [["fx_stale"], "uses old exchange rates"],
    [["fx_stale", "price_stale"], "uses old prices and exchange rates"],
  ])("shows the total of a portfolio with only %j and says what is old", async (flags, text) => {
    mockPage(http.get("/api/v1/portfolio/holdings", () => HttpResponse.json(staleHoldings(flags))));
    renderPage();
    const value = (
      await screen.findByRole("heading", { level: 2, name: "Portfolio value" })
    ).closest("section") as HTMLElement;
    await within(value).findByText("1,100.00 USD");
    expect(value).toHaveClass("card-partial");
    expect(within(value).getByText("Partial")).toBeInTheDocument();
    expect(within(value).getByText(`As of 2026-03-31 in USD · ${text}`)).toBeInTheDocument();
    expect(within(value).getByText(/4 of 4 lines valued · 1 stale/)).toBeInTheDocument();
    expect(within(value).queryByText(/known values only/)).not.toBeInTheDocument();
  });

  it("says known values only when a price is missing and another one is old", async () => {
    const report = partialHoldings();
    const { stale_inputs, lines_stale } = staleHoldings(["price_stale"]).data_coverage;
    const data_coverage = { ...report.data_coverage, stale_inputs, lines_stale };
    mockPage(
      http.get("/api/v1/portfolio/holdings", () => HttpResponse.json({ ...report, data_coverage })),
    );
    renderPage();
    expect(
      await screen.findByText(/known values only; not a complete portfolio value/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/uses old/)).not.toBeInTheDocument();
  });

  it("explains an unknown quantity in words", async () => {
    mockPage(
      http.get("/api/v1/portfolio/holdings", () =>
        HttpResponse.json(holdings({ items: [holding({ quantity: null })] })),
      ),
    );
    renderPage();
    const table = await screen.findByRole("table", { name: "Holdings" });
    expect(within(table).getByText("Quantity not verified")).toBeInTheDocument();
  });

  it("refetches holdings and performance in the report currency chosen in the switch", async () => {
    mockPage();
    renderPage();
    await screen.findByRole("table", { name: "Holdings" });
    expect(queriesTo(HOLDINGS).at(-1)?.get("currency")).toBe("USD");
    expect(queriesTo(HOLDINGS).at(-1)?.get("as_of")).toBe("2026-03-31");
    const perfUrl = queriesTo(PERFORMANCE).at(-1);
    expect(perfUrl?.get("start")).toBe("2025-12-31");
    expect(perfUrl?.get("end")).toBe("2026-03-31");

    await userEvent.click(screen.getByRole("button", { name: "CRC" }));
    await waitFor(() => {
      expect(queriesTo(HOLDINGS).at(-1)?.get("currency")).toBe("CRC");
      expect(queriesTo(PERFORMANCE).at(-1)?.get("currency")).toBe("CRC");
    });
    expect(screen.getByText("CRC", { selector: "strong" })).toBeInTheDocument();
  });

  it("uses the currency from the URL without waiting for the workspace", async () => {
    mockPage();
    renderPage(`/?${PERIOD}&currency=CRC`);
    await screen.findByRole("table", { name: "Holdings" });
    expect(queriesTo(HOLDINGS).every((u) => u.get("currency") === "CRC")).toBe(true);
  });

  it("shows loading, error and empty states", async () => {
    mockPage(
      http.get("/api/v1/portfolio/holdings", () => apiError(500, "internal", "Synthetic failure.")),
      http.get("/api/v1/portfolio/performance", () => new Promise<Response>(() => undefined)),
    );
    renderPage();
    expect(screen.getByRole("status", { name: "Loading performance" })).toBeInTheDocument();
    expect(
      await screen.findByText(/Holdings could not be loaded: Synthetic failure/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Cash could not be loaded/)).toBeInTheDocument();
  });

  it("says that the home currency is unknown instead of loading forever, and can retry", async () => {
    let fails = true;
    mockPage(
      http.get("/api/v1/workspace", () =>
        fails ? apiError(500, "internal", "Synthetic failure.") : HttpResponse.json(WORKSPACE),
      ),
    );
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The home currency could not be loaded: Synthetic failure.",
    );
    expect(screen.queryByRole("status", { name: /^Loading/ })).not.toBeInTheDocument();
    // The API needs a currency for these reports, so nothing is asked without one.
    expect(queriesTo(HOLDINGS)).toHaveLength(0);

    fails = false;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("table", { name: "Holdings" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("reports in a chosen currency when the home currency could not be loaded", async () => {
    mockPage(http.get("/api/v1/workspace", () => apiError(500, "internal", "Synthetic failure.")));
    renderPage();
    await screen.findByRole("alert");
    await userEvent.click(screen.getByRole("button", { name: "CRC" }));
    expect(await screen.findByRole("table", { name: "Holdings" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows an empty holdings state", async () => {
    mockPage(
      http.get("/api/v1/portfolio/holdings", () =>
        HttpResponse.json(
          holdings({
            items: [],
            known_total: "0",
            known_holdings: "0",
            known_cash: "0",
            total: "0",
          }),
        ),
      ),
    );
    renderPage();
    expect(await screen.findByText(/No security positions as of 2026-03-31/)).toBeInTheDocument();
    expect(screen.getByText("No broker cash accounts.")).toBeInTheDocument();
  });

  it("rejects a period whose start is not before its end without calling performance", async () => {
    mockPage();
    renderPage("/?start=2026-03-31&end=2026-03-31");
    expect(
      await screen.findByText("The start date must be before the end date."),
    ).toBeInTheDocument();
    await screen.findByRole("table", { name: "Holdings" });
    expect(queriesTo(PERFORMANCE)).toHaveLength(0);
    // One mistake, one alert; the four cards only say what they wait for.
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getAllByText("Choose a start date before the end date.")).toHaveLength(4);
  });

  it("names the currencies and the date of a missing exchange rate", async () => {
    const report = holdings({
      status: "partial",
      total: null,
      missing_inputs: [
        {
          kind: "fx_rate",
          currency_pair: "EUR/USD",
          date: "2026-03-31",
          reason: "no_observation",
        },
      ],
    });
    mockPage(http.get("/api/v1/portfolio/holdings", () => HttpResponse.json(report)));
    renderPage();
    const missing = await screen.findByRole("list", { name: "Missing inputs" });
    expect(missing).toHaveTextContent("FX rate: missing · EUR/USD as of 2026-03-31");
  });

  it("changes the period with a preset and keeps it in the URL", async () => {
    mockPage();
    const router = renderPage();
    await screen.findByRole("table", { name: "Holdings" });
    await userEvent.click(screen.getByRole("button", { name: "YTD" }));
    const params = new URLSearchParams(router.state.location.search);
    expect(params.get("start")).toMatch(/^\d{4}-12-31$/);
    expect(screen.getByRole("button", { name: "YTD" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByLabelText("To (as of)")).toHaveValue(params.get("end"));
    expect(screen.getByRole("form", { name: "Performance period" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Period presets" })).toBeInTheDocument();
  });
});

describe("investments helpers", () => {
  it("groups cash by currency with exact sums and never turns unknown into zero", () => {
    const second = holding({
      ...CASH_USD,
      account_id: "x",
      account_label: "Second",
      native_value: "10.5",
      market_value: "10.5",
    });
    const rows = cashByCurrency([holding({}), CASH_USD, second, CASH_CRC]);
    expect(rows.map((r) => r.currency)).toEqual(["CRC", "USD"]);
    expect(rows[1]?.native).toBe("400.50000000");
    expect(rows[1]?.accounts).toHaveLength(2);
    const missing = cashByCurrency([
      holding({ ...CASH_CRC, market_value: null, fx_rate_date: null, status: "missing" }),
    ]);
    expect(missing[0]?.value).toBeNull();
    expect(missing[0]?.missing).toBe(1);
  });

  it("builds the cumulative TWR path only for an available TWR", () => {
    const twr = performance().twr;
    expect(growthPoints(twr)).toEqual([
      { date: "2025-12-31", cumulative: "0", plotted: 0 },
      { date: "2026-02-15", cumulative: "0.1000000000", plotted: 10 },
      { date: "2026-03-31", cumulative: "0.1000000000", plotted: 10 },
    ]);
    expect(growthPoints(partialPerformance().twr)).toBeNull();
    const first = twr.subperiods[0];
    if (!first) throw new Error("fixture has sub-periods");
    const empty = { ...first, period_return: null, cumulative_return: null };
    expect(growthPoints({ ...twr, subperiods: [empty, first] })).toBeNull();
  });

  it("shows the API's cumulative return in the chart tooltip, not one from the browser", () => {
    const point = { date: "2026-02-15", cumulative: "0.1234567891", plotted: 99 };
    const { rerender } = render(<GrowthTooltip active payload={[{ payload: point }]} />);
    expect(screen.getByText("Cumulative TWR: 12.35%")).toBeInTheDocument();
    // A small return is written out: it is not zero.
    rerender(
      <GrowthTooltip active payload={[{ payload: { ...point, cumulative: "-0.0000100000" } }]} />,
    );
    expect(screen.getByText("Cumulative TWR: -0.001%")).toBeInTheDocument();
  });

  it("derives quality badges for stale, missing and snapshot inputs", () => {
    expect(holdingBadges(holding({}))).toEqual([]);
    expect(holdingBadges(SEC_B_EUR)).toEqual(["Snapshot price", "Snapshot quantity"]);
    expect(holdingBadges(holding({ status: "stale", quality: ["price_stale"] }))).toEqual([
      "Stale",
      "Stale price",
    ]);
    expect(holdingBadges(holding({ status: "missing", quality: ["fx_missing"] }))).toEqual([
      "Missing value",
      "Missing FX rate",
    ]);
  });

  it("builds (start, end] presets", () => {
    const presets = periodPresets(new Date(2026, 4, 31));
    expect(presets.map((p) => [p.label, p.range.start, p.range.end])).toEqual([
      ["3M", "2026-02-28", "2026-05-31"],
      ["6M", "2025-11-30", "2026-05-31"],
      ["12M", "2025-05-31", "2026-05-31"],
      ["YTD", "2025-12-31", "2026-05-31"],
    ]);
    expect(portfolioReason("opening_lot_not_in_history")).toBe(
      "Opening lot not in imported history",
    );
    expect(portfolioReason("something_new")).toBe("something_new");
  });
});
