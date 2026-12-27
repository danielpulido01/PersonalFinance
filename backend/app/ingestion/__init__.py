"""Ingestion: mapping, staging, validation, reconciliation.

WI-04 (this package today): ``profiles`` (versioned ImportProfileConfig), ``file_validation``
(size/extension/signature/archive checks), ``contracts`` (ImportAdapter, ImportResult), ``tabular``
(shared row mapper), ``adapters`` (csv, xlsx), ``fingerprint`` and ``profile_service``. Reading
CSV files and parsing cells is shared with market data: see :mod:`app.tabular`.

Shared by both kinds of import: ``review`` (staged rows, duplicate review, counters, stages) and
``batch_source`` (the approval steps that differ between statements and broker reports).

WI-05: ``staging`` (upload -> encrypted source file -> batch -> parse job -> staged rows),
``dedup`` (stable-ID / fingerprint+occurrence duplicate classification) and ``approval``
(atomic, idempotent posting of reviewed rows). TODO(WI-08): reconciliation.
"""
