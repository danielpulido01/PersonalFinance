export type TileState = "known" | "check" | "missing";

export interface CoverageTile {
  id: string;
  label: string;
  state: TileState;
}

/** "3 of 7 balances known, 2 to check, 2 missing": the tile floor in words. */
export function tileSummary(tiles: readonly CoverageTile[], noun: string): string {
  const count = (s: TileState) => tiles.filter((t) => t.state === s).length;
  const parts = [`${count("known")} of ${tiles.length} ${noun} known`];
  if (count("check") > 0) parts.push(`${count("check")} to check`);
  if (count("missing") > 0) parts.push(`${count("missing")} missing`);
  return parts.join(", ");
}

/** Tiles not laid yet on the decorative floor, as `col,row`. */
const BARE: ReadonlySet<string> = new Set([
  "7,3",
  "8,3",
  "8,4",
  "3,6",
  "6,7",
  "7,7",
  "2,9",
  "8,9",
  "5,10",
  "6,10",
  "4,11",
]);

export function mosaicTiles(cols: number, rows: number) {
  return Array.from({ length: cols * rows }, (_, i) => {
    const col = i % cols;
    const row = Math.floor(i / cols);
    const state: TileState = BARE.has(`${col},${row}`) ? "missing" : "known";
    return { col, row, state };
  });
}
