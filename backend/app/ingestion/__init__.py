"""Ingestion: mapping, staging, validation, reconciliation.

WI-04 (this package today): ``profiles`` (versioned ImportProfileConfig), ``parsing`` (strict
locale-aware Decimal/date parsing), ``file_validation`` (size/extension/signature/archive
checks), ``contracts`` (ImportAdapter, ImportResult), ``tabular`` (shared row mapper),
``adapters`` (csv, xlsx), ``fingerprint`` and ``profile_service``.

WI-05: ``staging`` (upload -> encrypted source file -> batch -> parse job -> staged rows),
``dedup`` (stable-ID / fingerprint+occurrence duplicate classification) and ``approval``
(atomic, idempotent posting of reviewed rows). TODO(WI-08): reconciliation.
"""
