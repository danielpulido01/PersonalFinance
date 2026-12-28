import { http, HttpResponse } from "msw/http";
import { AUTHED, HEALTH, WORKSPACE } from "./fixtures";

/** What the app itself loads around every page for an owner who is signed in. */
export const APP_HANDLERS = [
  http.get("/api/v1/auth/status", () => HttpResponse.json(AUTHED)),
  http.get("/api/v1/health", () => HttpResponse.json(HEALTH)),
  http.get("/api/v1/workspace", () => HttpResponse.json(WORKSPACE)),
];
