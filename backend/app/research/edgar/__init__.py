"""SEC EDGAR integration: submissions + XBRL companyfacts for watchlisted issuers (WI-19).

* :mod:`.cik` - CIK normalization and the (allowlisted) SEC source URLs.
* :mod:`.ratelimit` - process-wide rate limiter shared by every SEC request (2 req/s default).
* :mod:`.cache` - response cache with provenance (SHA-256, ETag/Last-Modified, times).
* :mod:`.client` - httpx client: required User-Agent, allowlisted hosts, no off-host redirects,
  conditional requests, bounded retries with backoff on 429/5xx.
* :mod:`.parse` - pure parsers for SEC-shaped JSON.
* :mod:`.metrics` - deterministic annual comparable metric selection (explicit tag mapping).
* :mod:`.service` - persistence (issuer/filing/fact/watchlist) and the sync use case.

Research code never imports private-schema modules (``tests/unit/test_research_boundary.py``).
"""
