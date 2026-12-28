import { describe, expect, it } from "vitest";
import { reasonLabel } from "./reasons";

describe("reasonLabel", () => {
  it("words the same code by the report that it comes from", () => {
    expect(reasonLabel("no_observation")).toBe("No FX rate");
    expect(reasonLabel("no_observation", "portfolio")).toBe("No observation");
    expect(reasonLabel("price_missing")).toBe("No price");
    expect(reasonLabel("price_missing", "portfolio")).toBe("Missing price");
  });

  it("uses the finance text where the portfolio has none, and shows unknown codes", () => {
    expect(reasonLabel("in_transit, fx_missing,something_new", "portfolio")).toBe(
      "In transit, Missing FX rate, something_new",
    );
  });
});
