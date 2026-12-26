"""Deterministic personal-finance reports (blueprint section 6): cash flow and net worth.

* :mod:`app.finance.inputs` - plain, versionable input snapshot (accounts, postings, FX).
* :mod:`app.finance.classify` - reporting classification of a posting (section 3 patterns).
* :mod:`app.finance.conversion` - presentation FX for report items (missing is never zero).
* :mod:`app.finance.cashflow` / :mod:`app.finance.networth` - pure report calculations.
* :mod:`app.finance.envelope` - the report envelope, coverage and the input manifest hash.
* :mod:`app.finance.repository` - the only module here that touches the database.
"""
