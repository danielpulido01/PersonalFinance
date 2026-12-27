import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

// jsdom has no modal dialogs; these keep the open/closed state that browsers manage.
HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
  this.open = true;
};
HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
  this.open = false;
};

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
