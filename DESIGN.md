---
name: Wealth Intelligence
colors:
  petrol-900: "#0c3a42"
  petrol-700: "#0b6470"
  petrol-100: "#d6e8ea"
  ochre-400: "#f0b429"
  oxide-600: "#a32a40"
  ground: "#e9efef"
  surface: "#ffffff"
  ink: "#14262b"
  ink-2: "#4a5d62"
typography:
  family: Archivo Variable (self-hosted, weight and width axes)
rounded:
  panel: 10px
  control: 6px
  chip: 4px
---

# Design

The look comes from *mosaico*, the patterned cement tile floors of Costa Rican houses: mineral pigments, a repeating petal, and a pattern that only closes when every tile is laid.

Tokens live in `frontend/src/index.css`, chart constants in `frontend/src/shared/ui/chartTheme.ts`. Change a value there, not in a component.

## Signature: the coverage floor

`CoverageFloor` draws one tile per balance or holding.

| Tile | Meaning |
|---|---|
| Laid, with petals | The value is known |
| Hatched | There is a value, but an input needs checking (stale, unreconciled, in transit) |
| Bare, dashed | The value is missing |

Laid tiles come first, so missing inputs read as a gap in the floor. A caption always states the same counts in words. Use tiles only for real coverage. The sign-in floor and the brand mark are the two decorative exceptions.

## Color

- **Petrol** carries the navigation rail, the lead figure of a page and primary buttons.
- **Ochre** marks the current page and laid tiles.
- **Oxide** is for destructive actions, errors and negative amounts.
- Status chips pair a word with a tint. A dashed border always means missing or unverified.
- Chart series use four slots in a fixed order: petrol, ochre, oxide, indigo. They passed the colorblind and contrast checks on white. Re-validate them if you change one.
- Light theme only.

`.card-lead` redefines the text, line and status tokens for its dark ground, so components inside it need no variants.

## Type

One family. Page titles and headline figures use a wider cut (112%); everything else is normal width. Figures are tabular wherever they line up. Sentence case throughout, no uppercase labels.

## Layout

- A left rail on wide screens becomes a top bar with scrolling navigation below 56rem.
- Reports use a 12-column grid. Each page has one lead panel at most.
- Wide tables scroll inside `.table-scroll`; the page itself never scrolls sideways.
- Tables that repeat the same columns share fixed widths so the columns line up.

## Amounts

`Amount` shows two decimals and keeps the exact value in its tooltip. A nonzero value that would round to zero is shown in full. Unknown values are an em dash with a reason.

## Dates

Calendar dates, such as a booking date, are shown as they are. Moments, such as an upload, use `Instant`: the workspace's time zone, with the time and the zone in the tooltip. The owner chooses that zone in setup or in Settings; `useToday` gives the current day in it, for example to end a period.

## Motion

State changes only, 150 to 220 ms. Charts do not animate. Reduced-motion settings remove all of it.
