import type {
  AuthStatusResponse,
  HealthResponse,
  WorkspaceResponse,
} from "../api/generated/api.schemas";

// SYNTHETIC test data only. Data of one page lives in the `fixtures.ts` of its feature.

export const AUTHED: AuthStatusResponse = { setup_required: false, authenticated: true };
export const SIGNED_OUT = { ...AUTHED, authenticated: false };
export const HEALTH: HealthResponse = { status: "ok", version: "0.1.0" };

export const WORKSPACE: WorkspaceResponse = {
  id: "00000000-0000-4000-8000-000000000001",
  name: "Synthetic workspace",
  home_currency: "USD",
  book_currency: "USD",
  timezone: "America/Costa_Rica",
};
