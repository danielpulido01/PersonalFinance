import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse, type HttpHandler } from "msw/http";
import { describe, expect, it } from "vitest";
import { WORKSPACE } from "../../test/fixtures";
import { APP_HANDLERS } from "../../test/handlers";
import { renderApp } from "../../test/renderApp";
import { apiError, mockApi, requestsTo } from "../../test/server";
import type { ImportProfile, JobRead } from "./api";
import { PHRASE, settingsOverview } from "./fixtures";

// All data below is SYNTHETIC.

const JOB: JobRead = {
  id: "00000000-0000-4000-8000-000000000001",
  job_type: "settings.backup",
  state: "queued",
  attempts: 0,
  max_attempts: 1,
  next_run_at: "2026-01-02T00:00:00Z",
  error_code: null,
  created_at: "2026-01-02T00:00:00Z",
  finished_at: null,
};

const PROFILES: ImportProfile[] = [
  {
    id: "00000000-0000-4000-8000-0000000000aa",
    name: "Synthetic USD card",
    version: 2,
    format: "csv",
    configuration: {} as ImportProfile["configuration"],
    created_at: "2026-01-01T00:00:00Z",
  },
];

function renderSettings(...extra: HttpHandler[]) {
  mockApi(
    ...extra,
    ...APP_HANDLERS,
    http.get("/api/v1/settings", () => HttpResponse.json(settingsOverview())),
    http.get("/api/v1/import-profiles", () => HttpResponse.json(PROFILES)),
  );
  return renderApp("/settings");
}

describe("SettingsPage", () => {
  it("shows profiles, freshness, local controls and secret status without values", async () => {
    renderSettings();
    expect(await screen.findByText("Synthetic USD card")).toBeInTheDocument();
    expect(screen.getByText("Statement imports (CSV/XLSX)")).toBeInTheDocument();
    expect(screen.getByText("2025-12-31")).toBeInTheDocument();
    expect(screen.getAllByText("Never").length).toBeGreaterThan(0);
    expect(screen.getByText(/off \(no analytics/)).toBeInTheDocument();
    expect(screen.getByText("Configured")).toBeInTheDocument();
    expect(screen.getByText(/reduces future auditability/)).toBeInTheDocument();
    const [profileRequest] = requestsTo("GET /api/v1/import-profiles");
    expect(profileRequest).toBeDefined();
    // No client-chosen workspace: the server uses the session's.
    expect(profileRequest?.headers.has("X-Workspace-ID")).toBe(false);
  });

  it("changes the time zone, and the times on the page follow", async () => {
    let body: unknown;
    renderSettings(
      http.patch("/api/v1/workspace", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ ...WORKSPACE, timezone: "Asia/Tokyo" });
      }),
    );
    const select = await screen.findByRole("combobox", { name: "Time zone" });
    expect(select).toHaveValue("America/Costa_Rica");
    const save = screen.getByRole("button", { name: "Save time zone" });
    expect(save).toBeDisabled();
    expect(await screen.findByText("2026-01-01 04:00")).toBeInTheDocument();

    await userEvent.selectOptions(select, "Asia/Tokyo");
    await userEvent.click(save);
    expect(await screen.findByText("Time zone saved.")).toBeInTheDocument();
    expect(body).toEqual({ timezone: "Asia/Tokyo" });
    expect(select).toHaveValue("Asia/Tokyo");
    expect(save).toBeDisabled();
    expect(screen.getByText("2026-01-01 19:00")).toBeInTheDocument();
  });

  it("keeps the choice and explains when the server does not know the time zone", async () => {
    renderSettings(
      http.patch("/api/v1/workspace", () =>
        apiError(422, "validation_error", "The request failed validation.", "timezone"),
      ),
    );
    const select = await screen.findByRole("combobox", { name: "Time zone" });
    await userEvent.selectOptions(select, "Asia/Tokyo");
    await userEvent.click(screen.getByRole("button", { name: "Save time zone" }));
    expect(
      await screen.findByText("The server does not know this time zone. Choose another one."),
    ).toBeInTheDocument();
    expect(select).toHaveValue("Asia/Tokyo");
  });

  it("starts a backup job and shows its status", async () => {
    renderSettings(
      http.post("/api/v1/settings/backup", () => HttpResponse.json(JOB, { status: 202 })),
      http.get(`/api/v1/jobs/${JOB.id}`, () => HttpResponse.json({ ...JOB, state: "succeeded" })),
    );
    await userEvent.click(await screen.findByRole("button", { name: "Create encrypted backup" }));
    expect(await screen.findByText(/Job succeeded/)).toBeInTheDocument();
    expect(requestsTo("POST /api/v1/settings/backup")).toHaveLength(1);
  });

  it("disables backups and explains when no backup key is configured", async () => {
    renderSettings(http.get("/api/v1/settings", () => HttpResponse.json(settingsOverview(false))));
    const button = await screen.findByRole("button", { name: "Create encrypted backup" });
    expect(button).toBeDisabled();
    expect(screen.getByText(/separate backup key/)).toBeInTheDocument();
  });

  it("only arms the purge after the exact phrase and a password", async () => {
    let body: unknown = null;
    const router = renderSettings(
      http.post("/api/v1/settings/purge", async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({
          purged: true,
          rows_deleted: 10,
          jobs_deleted: 1,
          blobs_deleted: 1,
          cache_files_deleted: 0,
          model_files_deleted: 0,
          backups_deleted: 0,
          remnants: [],
        });
      }),
    );
    const submit = await screen.findByRole("button", { name: "Permanently delete private data" });
    expect(submit).toBeDisabled();
    const phraseInput = screen.getByLabelText(/to confirm/);
    await userEvent.type(phraseInput, "delete all private data");
    await userEvent.type(screen.getByLabelText(/Password/), "synthetic-pass");
    expect(submit).toBeDisabled(); // case matters
    await userEvent.clear(phraseInput);
    await userEvent.type(phraseInput, PHRASE);
    expect(submit).toBeEnabled();
    await userEvent.click(submit);
    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/setup");
    });
    expect(body).toEqual({
      confirmation: PHRASE,
      password: "synthetic-pass",
      delete_backups: false,
    });
  });

  it("asks for a started job until it finishes, then updates the last successful backup", async () => {
    let polls = 0;
    renderSettings(
      http.post("/api/v1/settings/backup", () => HttpResponse.json(JOB, { status: 202 })),
      http.get(`/api/v1/jobs/${JOB.id}`, () => {
        polls += 1;
        return HttpResponse.json({ ...JOB, state: polls > 1 ? "succeeded" : "running" });
      }),
      http.get("/api/v1/settings", () => {
        const body = settingsOverview();
        if (polls > 1) body.backup.last_backup_at = "2026-01-02T00:05:00Z";
        return HttpResponse.json(body);
      }),
    );
    await userEvent.click(await screen.findByRole("button", { name: "Create encrypted backup" }));
    const backup = await screen.findByText(/^Last successful backup:/);
    await waitFor(
      () => {
        expect(backup).toHaveTextContent("Last successful backup: 2026-01-01 18:05");
      },
      { timeout: 4000 },
    );
    expect(polls).toBe(2);
  });

  it("shows the server error and its code when the password is wrong, without a new session check", async () => {
    const router = renderSettings(
      http.post("/api/v1/settings/purge", () =>
        apiError(401, "invalid_credentials", "The password is incorrect.", "password"),
      ),
    );
    const phraseInput = await screen.findByLabelText(/to confirm/);
    await userEvent.type(phraseInput, PHRASE);
    await userEvent.type(screen.getByLabelText(/Password/), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Permanently delete private data" }));
    expect(
      await screen.findByText("The password is incorrect. (invalid_credentials)"),
    ).toBeInTheDocument();
    // A wrong password is a 401 too, but it says nothing about the session.
    expect(router.state.location.pathname).toBe("/settings");
    expect(requestsTo("GET /api/v1/auth/status")).toHaveLength(1);
  });
});
