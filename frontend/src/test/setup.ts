import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

// No network in tests: any fetch that a test did not stub fails loudly.
beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn(() => Promise.reject(new Error("Unexpected network call in test; stub fetch."))),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
