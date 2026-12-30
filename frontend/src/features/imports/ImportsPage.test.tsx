import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse, type HttpHandler, type HttpResponseResolver } from "msw/http";
import { describe, expect, it } from "vitest";
import { needsPolling } from "../../api/queries/imports";
import { buildDecisions, reviewTotals } from "./decisions";
import {
  ACCOUNT,
  ACCOUNT_ID,
  IMPORT_ID,
  PROFILE,
  PROFILE_ID,
  ROWS,
  detail,
  job,
  summary,
} from "./fixtures";
import { CurrencySwitch } from "../../shared/ui/CurrencySwitch";
import { WORKSPACE } from "../../test/fixtures";
import { renderRoute } from "../../test/render";
import { apiError, bodiesTo, mockApi, requestsTo } from "../../test/server";
import { ImportsPage } from "./ImportsPage";

// All data is SYNTHETIC; no network is used.

function renderPage(at = "/imports") {
  return renderRoute(
    <>
      <CurrencySwitch />
      <ImportsPage />
    </>,
    at,
  );
}

/** An API with one account and one profile; `extra` handlers win. */
function mockPage(...extra: HttpHandler[]) {
  mockApi(
    ...extra,
    http.get("/api/v1/workspace", () => HttpResponse.json(WORKSPACE)),
    http.get("/api/v1/accounts", () => HttpResponse.json([ACCOUNT])),
    http.get("/api/v1/import-profiles", ({ request }) => {
      // The server scopes profiles to the session's workspace; no client-sent id.
      expect(request.headers.has("X-Workspace-ID")).toBe(false);
      return HttpResponse.json([PROFILE]);
    }),
    http.get("/api/v1/imports", () => HttpResponse.json([])),
    http.get(`/api/v1/imports/${IMPORT_ID}/rows`, () =>
      HttpResponse.json({ items: ROWS, next_cursor: null }),
    ),
  );
}

const UPLOAD = "POST /api/v1/imports";
const APPROVE = `POST /api/v1/imports/${IMPORT_ID}/approve`;

describe("Imports wizard: upload", () => {
  it("uploads the file as multipart, shows retry status, then the preview", async () => {
    const user = userEvent.setup();
    let polls = 0;
    mockPage(
      http.post("/api/v1/imports", () =>
        HttpResponse.json(
          {
            ...detail({
              status: "uploaded",
              revision: 1,
              counters: { ...detail().counters, rows: null, valid: null, invalid: null },
              job: job({
                state: "queued",
                attempts: 1,
                error_code: "storage_busy",
                finished_at: null,
              }),
            }),
            reimport: false,
          },
          { status: 201 },
        ),
      ),
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => {
        polls += 1;
        return HttpResponse.json(detail());
      }),
    );
    renderPage();

    const account = await screen.findByRole("combobox", { name: "Account" });
    await user.selectOptions(account, ACCOUNT_ID);
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Import profile" }),
      PROFILE_ID,
    );
    const file = new File(["Posted Date,Amount\n"], "synthetic.csv", { type: "text/csv" });
    await user.upload(screen.getByLabelText("Statement file"), file);
    await user.click(screen.getByRole("button", { name: "Upload" }));

    // Retry status from the job (attempt 1 failed, next attempt scheduled).
    expect(
      await screen.findByText(/Retrying: attempt 1 of 5 failed \(storage_busy\)/),
    ).toHaveTextContent(/next attempt 2026-02-01 04:00$/);
    const [upload] = requestsTo(UPLOAD);
    const body = await upload?.formData();
    expect(body?.get("account_id")).toBe(ACCOUNT_ID);
    expect(body?.get("profile_id")).toBe(PROFILE_ID);
    expect((body?.get("file") as File | undefined)?.name).toBe("synthetic.csv");

    // Polling picks up the parsed batch and loads the staged rows.
    expect(await screen.findByTestId("row-1", {}, { timeout: 4000 })).toBeInTheDocument();
    expect(polls).toBeGreaterThan(0);
    expect(screen.getByText("Review required")).toBeInTheDocument();
    expect(screen.getByText("Unverified")).toBeInTheDocument();
    // Nothing was approved automatically.
    expect(requestsTo(APPROVE)).toHaveLength(0);
  });

  it("shows upload errors from the API", async () => {
    const user = userEvent.setup();
    mockPage(
      http.post("/api/v1/imports", () =>
        apiError(422, "unsupported_file", "Only CSV or XLSX files are accepted.", "file"),
      ),
    );
    renderPage();
    await user.selectOptions(await screen.findByRole("combobox", { name: "Account" }), ACCOUNT_ID);
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Import profile" }),
      PROFILE_ID,
    );
    await user.upload(screen.getByLabelText("Statement file"), new File(["x"], "synthetic.csv"));
    await user.click(screen.getByRole("button", { name: "Upload" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Only CSV or XLSX files are accepted.",
    );
  });

  it("tells the owner when the exact file was already uploaded", async () => {
    const user = userEvent.setup();
    mockPage(
      http.post("/api/v1/imports", () => HttpResponse.json({ ...detail(), reimport: true })),
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(detail())),
    );
    renderPage();
    await user.selectOptions(await screen.findByRole("combobox", { name: "Account" }), ACCOUNT_ID);
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Import profile" }),
      PROFILE_ID,
    );
    await user.upload(screen.getByLabelText("Statement file"), new File(["x"], "synthetic.csv"));
    await user.click(screen.getByRole("button", { name: "Upload" }));
    expect(await screen.findByText(/already uploaded/)).toBeInTheDocument();
  });

  it("creates an account with the minimal form and selects it", async () => {
    const user = userEvent.setup();
    let accounts = [] as (typeof ACCOUNT)[];
    const created = {
      ...ACCOUNT,
      id: "00000000-0000-4000-8000-0000000000a2",
      label: "Synthetic checking",
      type: "asset" as const,
      subtype: "checking",
    };
    mockPage(
      http.get("/api/v1/accounts", () => HttpResponse.json(accounts)),
      http.post("/api/v1/accounts", () => {
        accounts = [created];
        return HttpResponse.json({ ...created, opening_entry_id: null }, { status: 201 });
      }),
    );
    renderPage();
    expect(await screen.findByText(/No accounts yet/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "New account" }));
    const form = screen.getByRole("form", { name: "New account" });
    await user.type(within(form).getByLabelText("Account alias"), "Synthetic checking");
    await user.click(within(form).getByRole("button", { name: "Create account" }));

    const account = await screen.findByRole("combobox", { name: "Account" });
    await waitFor(() => {
      expect(account).toHaveValue(created.id);
    });
    expect(await bodiesTo("POST /api/v1/accounts")).toEqual([
      {
        label: "Synthetic checking",
        type: "asset",
        subtype: "checking",
        currency: "USD",
      },
    ]);
  });

  it("shows an empty state when no import profile exists", async () => {
    mockPage(http.get("/api/v1/import-profiles", () => HttpResponse.json([])));
    renderPage();
    expect(await screen.findByText(/No import profiles yet/)).toBeInTheDocument();
  });
});

describe("Imports wizard: preview and decisions", () => {
  /** The import waits for review; approving it answers `approve`. */
  function mockReview(
    approve: HttpResponseResolver = () => HttpResponse.json({}, { status: 201 }),
  ) {
    mockPage(
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(detail())),
      http.post(`/api/v1/imports/${IMPORT_ID}/approve`, approve),
    );
  }

  it("previews validation errors and duplicate candidates side by side", async () => {
    mockReview();
    renderPage(`/imports?import=${IMPORT_ID}`);

    const invalid = await screen.findByTestId("row-3");
    expect(invalid).toHaveTextContent("Invalid");
    expect(invalid).toHaveTextContent("invalid_date (Posted Date)");
    // Amounts render from strings with grouping and no float artefacts.
    expect(screen.getByTestId("row-1")).toHaveTextContent("-1,234.10 USD");

    const comparison = screen.getByRole("table", { name: "Row 4 comparison" });
    expect(comparison).toHaveTextContent("SYNTHETIC STREAMING");
    expect(comparison).toHaveTextContent("SYNTHETIC STREAMING (PRIOR FILE)");
    expect(comparison).toHaveTextContent("fingerprint_match");

    await userEvent.setup().click(screen.getByRole("radio", { name: "Errors" }));
    expect(screen.queryByTestId("row-1")).not.toBeInTheDocument();
    expect(screen.getByTestId("row-3")).toBeInTheDocument();
  });

  it("requires a decision for candidates, shows totals and approves only on click", async () => {
    const user = userEvent.setup();
    let approved: unknown = null;
    mockReview(async ({ request }) => {
      approved = await request.json();
      return HttpResponse.json(
        {
          import_id: IMPORT_ID,
          status: "posted",
          revision: 3,
          accepted: 1,
          skipped: 1,
          rejected: 2,
          entry_ids: [],
          replayed: false,
        },
        { status: 201 },
      );
    });
    renderPage(`/imports?import=${IMPORT_ID}`);
    await screen.findByTestId("row-4");

    const approveButton = screen.getByRole("button", { name: /Approve and post/ });
    expect(approveButton).toBeDisabled();
    expect(screen.getByText("Undecided: 1")).toBeInTheDocument();
    // Exact decimal total of the two valid rows: -1234.10 + -0.20.
    expect(screen.getByText(/Net to post \(2 rows\): -1,234.30 USD/)).toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "Decision for row 4" }), "skip");
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Decision for row 2" }),
      "reject",
    );
    expect(screen.getByText("To post: 1")).toBeInTheDocument();
    expect(screen.getByText("To skip: 1")).toBeInTheDocument();
    expect(screen.getByText("To quarantine: 2")).toBeInTheDocument();
    expect(screen.getByText(/Net to post \(1 rows\): -1,234.10 USD/)).toBeInTheDocument();
    // Invalid rows can only be quarantined.
    expect(
      within(screen.getByRole("combobox", { name: "Decision for row 3" })).getAllByRole("option"),
    ).toHaveLength(1);

    expect(requestsTo(APPROVE)).toHaveLength(0);
    await user.click(screen.getByRole("button", { name: "Approve and post 1 rows" }));
    await waitFor(() => {
      expect(approved).not.toBeNull();
    });
    expect(approved).toEqual({
      revision: 2,
      accept_suggestions: false,
      decisions: [
        { row_number: 2, action: "reject" },
        { row_number: 4, action: "skip" },
      ],
    });
    expect(requestsTo(APPROVE)).toHaveLength(1);
  });

  it("explains a changed review instead of posting", async () => {
    const user = userEvent.setup();
    mockReview(() => apiError(409, "review_changed", "Other imports changed the review."));
    renderPage(`/imports?import=${IMPORT_ID}`);
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Decision for row 4" }),
      "accept",
    );
    await user.click(screen.getByRole("button", { name: /Approve and post/ }));
    expect(await screen.findByText(/The review changed since it was loaded/)).toBeInTheDocument();
  });

  it("keeps the review and its decisions when it cannot be reloaded", async () => {
    const user = userEvent.setup();
    let approved = false;
    mockPage(
      http.get(`/api/v1/imports/${IMPORT_ID}`, () =>
        approved ? apiError(500, "boom") : HttpResponse.json(detail()),
      ),
      http.post(`/api/v1/imports/${IMPORT_ID}/approve`, () => {
        approved = true;
        return apiError(422, "fx_rate_required");
      }),
    );
    renderPage(`/imports?import=${IMPORT_ID}`);
    const decision = () => screen.findByRole("combobox", { name: "Decision for row 4" });
    await user.selectOptions(await decision(), "accept");
    await user.click(screen.getByRole("button", { name: /Approve and post/ }));
    expect(await screen.findByText(/^Could not load the import: Synthetic/)).toBeInTheDocument();
    expect(await decision()).toHaveValue("accept");
    expect(screen.getByText(/^Approval failed/)).toBeInTheDocument();
  });

  it("asks for a recorded FX rate when the API requires one", async () => {
    const user = userEvent.setup();
    mockReview(() =>
      apiError(422, "fx_rate_required", "A recorded FX rate is required.", "fx_rate_id"),
    );
    renderPage(`/imports?import=${IMPORT_ID}`);
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Decision for row 4" }),
      "accept",
    );
    await user.click(screen.getByRole("button", { name: /Approve and post/ }));
    expect(await screen.findByLabelText(/Recorded FX rate ID/)).toBeInTheDocument();
  });

  it("shows a posted import read-only with quarantined rows still visible", async () => {
    const posted = detail({
      status: "posted",
      counters: { ...detail().counters, accepted: 2, skipped: 0, rejected: 2 },
    });
    const postedRows = ROWS.map((r) =>
      r.row_number <= 2
        ? { ...r, status: "posted" as const }
        : { ...r, status: "rejected" as const },
    );
    mockPage(
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(posted)),
      http.get(`/api/v1/imports/${IMPORT_ID}/rows`, () =>
        HttpResponse.json({ items: postedRows, next_cursor: null }),
      ),
    );
    renderPage(`/imports?import=${IMPORT_ID}`);
    expect(await screen.findByText(/Approved and posted/)).toBeInTheDocument();
    expect(await screen.findByTestId("row-3")).toHaveTextContent("Quarantined");
    expect(screen.queryByRole("button", { name: /Approve and post/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: /Decision for row/ })).not.toBeInTheDocument();
  });

  it("shows staged amounts exactly and leaves the reason of a missing one to the errors", async () => {
    const [first, , invalid] = ROWS;
    mockPage(
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(detail())),
      http.get(`/api/v1/imports/${IMPORT_ID}/rows`, () =>
        HttpResponse.json({
          items: [{ ...first, amount: "-1234.12345" }, invalid],
          next_cursor: null,
        }),
      ),
    );
    renderPage(`/imports?import=${IMPORT_ID}`);
    const exact = await screen.findByText("-1,234.12345 USD");
    expect(exact).toHaveClass("amount-negative");
    const row = screen.getByTestId("row-3");
    expect(within(row).getAllByText("—").length).toBeGreaterThan(0);
    expect(row).toHaveTextContent("invalid_date (Posted Date)");
    expect(row).not.toHaveTextContent("Input unknown");
  });

  it("names the missing columns of a file that could not be processed", async () => {
    mockPage(
      http.get(`/api/v1/imports/${IMPORT_ID}`, () =>
        HttpResponse.json(
          detail({
            status: "failed",
            file_error: "missing_columns",
            file_error_message:
              "Columns required by the import profile are missing: Posted Date, Amount.",
            job: job({ state: "succeeded" }),
          }),
        ),
      ),
    );
    renderPage(`/imports?import=${IMPORT_ID}`);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /^The file could not be processed: Columns required by the import profile are missing: Posted Date, Amount\.$/,
    );
    expect(screen.queryByTestId("row-1")).not.toBeInTheDocument();
  });
});

describe("Imports and the report currency", () => {
  const params = (router: ReturnType<typeof renderPage>) =>
    Object.fromEntries(new URLSearchParams(router.state.location.search));

  it("keeps the currency when an import is opened and left again", async () => {
    const user = userEvent.setup();
    mockPage(
      http.get("/api/v1/imports", () => HttpResponse.json([summary()])),
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(detail())),
    );
    const router = renderPage("/imports?currency=CRC");
    await user.click(await screen.findByRole("button", { name: "Open" }));
    expect(params(router)).toEqual({ currency: "CRC", import: IMPORT_ID });

    await user.click(screen.getByRole("button", { name: "Start a new import" }));
    expect(params(router)).toEqual({ currency: "CRC" });

    // Opening an import is a step the browser's Back button can undo.
    await act(() => router.navigate(-1));
    expect(params(router)).toEqual({ currency: "CRC", import: IMPORT_ID });
  });

  it("keeps a currency chosen while the file is uploading", async () => {
    const user = userEvent.setup();
    let finishUpload: (response: Response) => void = () => undefined;
    mockPage(
      http.post(
        "/api/v1/imports",
        () =>
          new Promise<Response>((resolve) => {
            finishUpload = resolve;
          }),
      ),
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(detail())),
    );
    const router = renderPage();
    await user.selectOptions(await screen.findByRole("combobox", { name: "Account" }), ACCOUNT_ID);
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "Import profile" }),
      PROFILE_ID,
    );
    await user.upload(screen.getByLabelText("Statement file"), new File(["x"], "synthetic.csv"));
    await user.click(screen.getByRole("button", { name: "Upload" }));
    await user.click(screen.getByRole("button", { name: "CRC" }));
    finishUpload(HttpResponse.json({ ...detail(), reimport: false }, { status: 201 }));
    expect(await screen.findByTestId("row-1")).toBeInTheDocument();
    expect(params(router)).toEqual({ currency: "CRC", import: IMPORT_ID });
  });
});

describe("Import history", () => {
  it("dates an evening upload by the workspace's clock, not by UTC", async () => {
    mockPage(
      http.get("/api/v1/imports", () =>
        HttpResponse.json([summary({ created_at: "2026-04-01T02:15:00Z" })]),
      ),
    );
    renderPage();
    const date = await screen.findByText("2026-03-31");
    expect(date).toHaveAttribute("title", "2026-03-31 20:15 (America/Costa_Rica)");
    expect(date).toHaveAttribute("datetime", "2026-04-01T02:15:00Z");
  });

  it("lists imports with status and reconciliation badges and opens one", async () => {
    const user = userEvent.setup();
    mockPage(
      http.get("/api/v1/imports", () =>
        HttpResponse.json([
          summary(),
          summary({
            id: "00000000-0000-4000-8000-0000000000c9",
            status: "uploaded",
            reconciliation_status: "pending",
            job: job({ state: "dead_letter", attempts: 5, error_code: "storage_busy" }),
          }),
        ]),
      ),
      http.get(`/api/v1/imports/${IMPORT_ID}`, () => HttpResponse.json(detail())),
    );
    const router = renderPage();
    const table = await screen.findByRole("table");
    expect(within(table).getByText("Review required")).toBeInTheDocument();
    expect(within(table).getByText("Unverified")).toBeInTheDocument();
    expect(within(table).getByText("Reconciliation pending")).toHaveClass("recon-pending");
    expect(within(table).getByText(/gave up after 5 attempts/)).toBeInTheDocument();
    expect(within(table).getAllByText("Synthetic card")).toHaveLength(2);

    const [openFirst] = within(table).getAllByRole("button", { name: "Open" });
    if (!openFirst) throw new Error("missing Open button");
    await user.click(openFirst);
    expect(router.state.location.search).toBe(`?import=${IMPORT_ID}`);
    expect(await screen.findByTestId("row-1")).toBeInTheDocument();
  });

  it("shows empty and error states", async () => {
    mockPage(
      http.get("/api/v1/imports", () => apiError(400, "internal_error", "Synthetic failure.")),
    );
    renderPage();
    expect(
      await screen.findByText(/Could not load imports: Synthetic failure./),
    ).toBeInTheDocument();
  });

  it("shows the empty state", async () => {
    mockPage();
    renderPage();
    expect(await screen.findByText(/No imports yet/)).toBeInTheDocument();
  });
});

describe("review logic", () => {
  it("defaults decisions like the backend and sends only overrides", () => {
    expect(buildDecisions(ROWS, {})).toEqual([]);
    const totals = reviewTotals(ROWS, {});
    expect(totals).toMatchObject({ accept: 2, skip: 0, reject: 1, undecided: 1 });
    expect(totals.acceptedByCurrency).toEqual([{ currency: "USD", total: "-1234.30", rows: 2 }]);
    // A choice that is not allowed for the row's status is ignored.
    expect(buildDecisions(ROWS, { 3: "accept", 4: "accept" })).toEqual([
      { row_number: 4, action: "accept" },
    ]);
  });

  it("polls only while the parse job is unfinished", () => {
    expect(needsPolling(undefined)).toBe(false);
    expect(needsPolling(detail({ job: job({ state: "queued" }) }))).toBe(true);
    expect(needsPolling(detail({ job: job({ state: "running" }) }))).toBe(true);
    expect(needsPolling(detail())).toBe(false);
    expect(needsPolling(detail({ status: "uploaded", job: null }))).toBe(true);
    expect(needsPolling(detail({ job: job({ state: "dead_letter" }) }))).toBe(false);
  });
});
