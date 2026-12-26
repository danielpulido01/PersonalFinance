# ADR 004: Immutable raw data, reversible derived state

- Status: Accepted (WI-02, WI-05, WI-07, WI-09, WI-15, WI-25)
- Date: 2026-12-26

## Context

Statements overlap, get re-exported, and get categorized wrongly. If an import or a
classification rewrote history in place, a wrong decision could not be audited or undone, and a
re-import could double count.

## Decision

* **Raw sources are immutable.** Each upload is stored once as an encrypted blob with its SHA-256
  (`private.source_file`); re-uploading identical bytes is detected by hash. Parsed rows are
  staged (`private.staged_row`) with errors and duplicate classes; nothing posts silently.
* **Stable identity.** A source event is identified by the provider's stable id scoped to
  account and namespace, or by `(fingerprint, occurrence)` when there is none
  (`app/ingestion/dedup.py`). Overlapping files produce `duplicate` (skipped) or
  `duplicate_candidate` rows that need an explicit owner decision. Nothing is collapsed by
  description and amount.
* **Approval is explicit and atomic**: it posts every accepted row in one transaction, with
  revision checks so a concurrent change stops the approval (`app/ingestion/approval.py`).
* **Derived state is reversible.** Posted entries are immutable; categorizing a transaction,
  confirming a transfer or correcting an amount writes a reversal and a replacement entry, so the
  history shows both. Category rules and model suggestions are versioned
  (`keywords-v1`, rules with ids) and only applied after review.
* **Every report is reproducible**: pure functions over input snapshots, with a calculation
  version and an `input_manifest_hash` over the ids of every posting, rate and price used.
* **Retention**: raw blobs expire after `WI_RAW_RETENTION_DAYS` (default 90; 0 keeps them). The
  hash, staged rows, events and entries remain, and the expiry is audited.

## Consequences

* Importing the same file twice changes nothing (`tests/integration/test_demo_ingest.py`
  re-runs the whole demo load and checks that nothing changed).
* A correction never loses information, and reversed pairs net out in every report.
* The database only grows; this is acceptable for personal volumes.
* Once a raw file has expired it cannot be re-parsed; the UI and docs warn about this.
* Purge is the one deliberate exception: it deletes all private rows and files after an explicit
  confirmation phrase and the owner password (runbook).
