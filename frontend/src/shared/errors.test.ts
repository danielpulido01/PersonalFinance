import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import { InputError, errorText } from "./errors";

const refused = new ApiError(429, { code: "rate_limited", message: "Synthetic refusal." });

describe("errorText", () => {
  it("shows the API's message, with the code or the page's own text on request", () => {
    expect(errorText(refused)).toBe("Synthetic refusal.");
    expect(errorText(refused, { showCode: true })).toBe("Synthetic refusal. (rate_limited)");
    expect(errorText(refused, { byCode: { rate_limited: "Wait." } })).toBe("Wait.");
    expect(errorText(refused, { byCode: { other: "Wait." } })).toBe("Synthetic refusal.");
  });

  it("shows the message of refused input, but not of an unexpected error", () => {
    expect(errorText(new InputError("Choose a date."))).toBe("Choose a date.");
    expect(errorText(new TypeError("x is undefined"))).toBe("Something went wrong.");
    expect(errorText(null, { fallback: "Login failed." })).toBe("Login failed.");
  });
});
