import { mosaicTiles, tileSummary, type CoverageTile, type TileState } from "./mosaicTiles";

const SIZE = 32;
/** Rendered tile edge in the coverage floor, in CSS pixels. */
const DRAWN = 44;
const ORDER: Record<TileState, number> = { known: 0, check: 1, missing: 2 };

/** A quarter disc of radius `r` centred on one corner of a tile; four adjacent tiles close it. */
function quarter(cornerX: number, cornerY: number, dx: number, dy: number, r: number): string {
  const sweep = dx * dy > 0 ? 1 : 0;
  return `M${cornerX + dx * r} ${cornerY}A${r} ${r} 0 0 ${sweep} ${cornerX} ${cornerY + dy * r}L${cornerX} ${cornerY}Z`;
}

function TileShape({ col, row, state }: { col: number; row: number; state: TileState }) {
  const x = col * SIZE;
  const y = row * SIZE;
  const right = col % 2 === 0;
  const bottom = row % 2 === 0;
  const cx = right ? x + SIZE : x;
  const cy = bottom ? y + SIZE : y;
  const dx = right ? -1 : 1;
  const dy = bottom ? -1 : 1;
  if (state === "missing") {
    return (
      <rect className="tile-bare" x={x + 2} y={y + 2} width={SIZE - 4} height={SIZE - 4} rx={1} />
    );
  }
  if (state === "check") {
    return (
      <>
        <rect className="tile-check" x={x + 1} y={y + 1} width={SIZE - 2} height={SIZE - 2} />
        <path
          className="tile-hatch"
          d={`M${x + 1} ${y + 17}L${x + 17} ${y + 1}M${x + 1} ${y + 31}L${x + 31} ${y + 1}M${x + 15} ${y + 31}L${x + 31} ${y + 15}`}
        />
      </>
    );
  }
  // Petal along the diagonal, a small quarter at the flower's heart, and a banded quarter in each
  // remaining corner; the bands meet their neighbours to form roundels between the flowers.
  const ox = x + x + SIZE - cx;
  const oy = y + y + SIZE - cy;
  return (
    <>
      <rect className="tile-ground" x={x} y={y} width={SIZE} height={SIZE} />
      <path
        className="tile-petal"
        d={`M${cx} ${cy}A${SIZE} ${SIZE} 0 0 1 ${ox} ${oy}A${SIZE} ${SIZE} 0 0 1 ${cx} ${cy}Z`}
      />
      <path
        className="tile-vein"
        d={`M${cx + dx * 9} ${cy + dy * 9}L${ox - dx * 9} ${oy - dy * 9}`}
      />
      <path className="tile-core" d={quarter(cx, oy, dx, -dy, 11)} />
      <path className="tile-light" d={quarter(cx, oy, dx, -dy, 5.5)} />
      <path className="tile-core" d={quarter(ox, cy, -dx, dy, 11)} />
      <path className="tile-light" d={quarter(ox, cy, -dx, dy, 5.5)} />
    </>
  );
}

/**
 * Coverage as a tile floor: one tile per input. Known inputs are laid, inputs to check are
 * hatched, and missing ones are bare. The caption states the same counts in words.
 */
export function CoverageFloor({ tiles, noun }: { tiles: CoverageTile[]; noun: string }) {
  if (tiles.length === 0) return null;
  // Two rows let laid tiles close into whole flowers; laid tiles come first so gaps read as gaps.
  const cols = tiles.length < 4 ? tiles.length : Math.min(12, Math.ceil(tiles.length / 2));
  const ordered = [...tiles].sort((a, b) => ORDER[a.state] - ORDER[b.state]);
  const rows = Math.ceil(tiles.length / cols);
  const summary = tileSummary(tiles, noun);
  return (
    <figure className="coverage-floor">
      <svg
        className="mosaic"
        width={cols * DRAWN}
        height={rows * DRAWN}
        viewBox={`0 0 ${cols * SIZE} ${rows * SIZE}`}
        aria-hidden="true"
      >
        {ordered.map((t, i) => (
          <g key={t.id}>
            <title>{t.label}</title>
            <TileShape col={i % cols} row={Math.floor(i / cols)} state={t.state} />
          </g>
        ))}
      </svg>
      <figcaption>{summary}</figcaption>
    </figure>
  );
}

/** Four tiles, one still to be laid: the product mark. */
export function BrandMark() {
  return (
    <svg className="mosaic brand-mark" viewBox="0 0 64 64" aria-hidden="true">
      <TileShape col={0} row={0} state="known" />
      <TileShape col={1} row={0} state="missing" />
      <TileShape col={0} row={1} state="known" />
      <TileShape col={1} row={1} state="known" />
    </svg>
  );
}

/** Decorative floor for the sign-in and setup screens. */
export function MosaicFloor() {
  const cols = 10;
  return (
    <svg
      className="mosaic mosaic-floor"
      viewBox={`0 0 ${cols * SIZE} ${14 * SIZE}`}
      preserveAspectRatio="xMidYMid slice"
      aria-hidden="true"
    >
      {mosaicTiles(cols, 14).map((t) => (
        <TileShape key={`${t.col}-${t.row}`} {...t} />
      ))}
    </svg>
  );
}
