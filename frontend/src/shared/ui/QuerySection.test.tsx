import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ApiError } from "../../api/client";
import { queryState } from "../asyncState";
import { QuerySection } from "./QuerySection";

const failure = new ApiError(500, { code: "boom", message: "Synthetic failure." });
const waiting = { data: undefined, error: null, isError: false };

function renderSection(query: Parameters<typeof queryState<string>>[0], blocked?: string) {
  render(
    <QuerySection
      title="Synthetic report"
      className="card"
      state={queryState(query, blocked)}
      loadingLabel="Loading the report"
      errorPrefix="The report could not be loaded"
    >
      {(text) => <p>{text}</p>}
    </QuerySection>,
  );
  return screen.getByRole("region", { name: "Synthetic report" });
}

describe("QuerySection", () => {
  it("shows a skeleton while the query loads or waits to be enabled", () => {
    expect(renderSection(waiting)).toContainElement(
      screen.getByRole("status", { name: "Loading the report" }),
    );
  });

  it("says what the user has to correct, without an alert, even when old data exists", () => {
    const section = renderSection({ ...waiting, data: "12.50 USD" }, "Choose a valid range.");
    expect(section).toHaveTextContent(/^Synthetic reportChoose a valid range\.$/);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows an error when there is nothing else to show", () => {
    renderSection({ data: undefined, error: failure, isError: true });
    expect(screen.getByRole("alert")).toHaveTextContent(
      /^The report could not be loaded: Synthetic failure\.$/,
    );
  });

  it("keeps the data and adds an alert when a refresh fails", () => {
    const section = renderSection({ data: "12.50 USD", error: failure, isError: true });
    expect(section).toHaveTextContent("12.50 USD");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The report could not be loaded: Synthetic failure. The last data loaded is still shown.",
    );
  });
});
