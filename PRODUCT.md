# Product

<!-- impeccable:product-schema 1 -->

Source: [docs/blueprint.md](docs/blueprint.md) and the shipped code. Items marked _(inferred)_ were not confirmed by the owner.

## Platform

web

## Users

One owner, running the app on their own computer, who keeps money in both US dollars and Costa Rican colones. They come to import a statement and settle its open questions, to check where they stand, and to research a few public companies. Sessions are seated, at a desktop or laptop, and often in the evening _(inferred)_.

A secondary audience sees only the synthetic demo: people evaluating the project from its README and screenshots.

## Product Purpose

Unify bank statements, card exports, brokerage reports and evidence-backed research in one local application whose figures can be audited. Success means the owner can trust a number, or see exactly why it cannot be trusted yet.

## Positioning

Every figure carries its evidence: a source, an as-of date, and a statement of what is missing. An incomplete total is labelled partial. An unknown value is never shown as zero.

## Operating Context

- Statements arrive as CSV, XLSX or IBKR Flex XML and pass through staging, duplicate decisions and explicit approval before anything posts.
- Reports can be read in USD or CRC. The rate is colones per dollar and has its own date.
- Private finance data and public research are kept separate in the database, the API and the interface.

## Capabilities and Constraints

- Local-first, single owner, no telemetry. No private data in browser storage; view state lives in the URL.
- Strict content security policy: only same-origin styles, scripts, fonts and connections.
- Money is handled as decimal strings and never converted to floats, except to place marks on a chart.
- Performance is charted only for fully covered periods.
- Terms to keep: net worth, partial, coverage, reconciliation, suspense, lineage, stale, quarantine, abstention.
- Not a trading system, a tax calculation or a financial adviser.

## Brand Commitments

Name: Wealth Intelligence. No existing logo, palette or typeface; the owner has given full freedom over the visual identity.

## Evidence on Hand

- Synthetic demo dataset in `demo/data` and `demo/public`. Every bank, account, issuer and amount is invented.
- There are no testimonials, customers or performance claims, and none may be invented.

## Product Principles

1. Show the gap. Missing, stale and partial are first-class states.
2. The figure comes first, with its evidence within reach.
3. Nothing posts, purges or overwrites without an explicit act by the owner.
4. Private and public never blur.
5. Color never carries meaning alone.

## Accessibility & Inclusion

Colorblind-safe charts with a table view for each one, text labels on every status, full keyboard operation, and WCAG 2.2 AA contrast.
