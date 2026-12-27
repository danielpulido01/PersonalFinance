import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CoverageFloor } from "./Mosaic";
import type { CoverageTile } from "./mosaicTiles";

const TILES: CoverageTile[] = [
  { id: "a", label: "Synthetic A: known", state: "known" },
  { id: "b", label: "Synthetic B: Stale FX rate", state: "check" },
  { id: "c", label: "Synthetic C: No market value", state: "missing" },
];

describe("CoverageFloor", () => {
  it("states the counts in words and draws a bare tile for a missing input", () => {
    const { container } = render(<CoverageFloor tiles={TILES} noun="balances" />);
    expect(screen.getByText("1 of 3 balances known, 1 to check, 1 missing")).toBeInTheDocument();
    expect(container.querySelectorAll(".tile-ground")).toHaveLength(1);
    expect(container.querySelectorAll(".tile-check")).toHaveLength(1);
    expect(container.querySelectorAll(".tile-bare")).toHaveLength(1);
  });

  it("renders nothing without inputs, rather than an empty or full floor", () => {
    const { container } = render(<CoverageFloor tiles={[]} noun="balances" />);
    expect(container).toBeEmptyDOMElement();
  });
});
