import { describe, expect, it } from "vitest";
import { formatDecimal, formatMoney, isNegative, sumDecimals } from "./money";

describe("formatDecimal", () => {
  it("groups digits and trims trailing zeros using strings only", () => {
    expect(formatDecimal("1234567.50000000")).toBe("1,234,567.5");
    expect(formatDecimal("-1000")).toBe("-1,000");
    expect(formatDecimal("0.00000000")).toBe("0");
    expect(formatDecimal("-0.00")).toBe("0");
    expect(formatDecimal("123456789012345678901234.12345678")).toBe(
      "123,456,789,012,345,678,901,234.12345678",
    );
    expect(formatDecimal("not a number")).toBe("not a number");
  });

  it("pads to a minimum number of fraction digits", () => {
    expect(formatDecimal("12.5", 2)).toBe("12.50");
    expect(formatDecimal("12.34567", 2)).toBe("12.34567");
  });
});

describe("formatMoney", () => {
  it("renders amounts with currency and never shows missing as zero", () => {
    expect(formatMoney("-1234.1", "USD")).toBe("-1,234.10 USD");
    expect(formatMoney("1500000.00000000", "CRC")).toBe("1,500,000.00 CRC");
    expect(formatMoney(null, "USD")).toBe("—");
    expect(formatMoney(undefined)).toBe("—");
  });
});

describe("isNegative", () => {
  it("detects negative non-zero values", () => {
    expect(isNegative("-0.01")).toBe(true);
    expect(isNegative("-0.00")).toBe(false);
    expect(isNegative("5")).toBe(false);
  });
});

describe("sumDecimals", () => {
  it("adds exactly (no binary float error)", () => {
    expect(sumDecimals(["0.1", "0.2"])).toBe("0.3");
    expect(sumDecimals(["-1234.10", "-0.20"])).toBe("-1234.30");
    expect(sumDecimals(["10", "-10.00"])).toBe("0.00");
    expect(sumDecimals(["9999999999999999.99999999", "0.00000001"])).toBe(
      "10000000000000000.00000000",
    );
    expect(sumDecimals([])).toBe("0");
  });

  it("returns null instead of guessing when a value is not a decimal", () => {
    expect(sumDecimals(["1.00", "abc"])).toBeNull();
  });
});
