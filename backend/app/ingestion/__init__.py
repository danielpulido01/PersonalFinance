"""Ingestion: mapping, staging, validation, reconciliation.

WI-04 (this package today): ``profiles`` (versioned ImportProfileConfig), ``parsing`` (strict
locale-aware Decimal/date parsing), ``file_validation`` (size/extension/signature/archive
checks), ``contracts`` (ImportAdapter, ImportResult), ``tabular`` (shared row mapper),
``adapters`` (csv, xlsx), ``fingerprint`` and ``profile_service``.

TODO(WI-05): staging and duplicate review.
"""
