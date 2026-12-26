# Evaluation and release tests (WI-23)

All inputs are SYNTHETIC: the demo dataset in `demo/data` and public-*shaped* SEC/FRED
responses in `demo/public` (invented issuers, filings and series). Nothing here measures
accuracy on real documents or real finances.

| What | Where | How to run (from `backend/` unless noted) | Report |
|---|---|---|---|
| Research benchmark v1 (31 questions, model-free) | `backend/tests/eval/research_benchmark_v1/` | `WI_EVAL_RESULTS=../docs/evaluation/results.md python -m uv run pytest tests/integration/test_research_benchmark.py` | [results.md](results.md) |
| Performance (1k-row CSV staging, p95 of common queries) | `backend/tests/eval/performance.py` | `python -m uv run python scripts/perf_benchmark.py` | [performance.md](performance.md) |
| Demo ingest through the API (idempotent) | `backend/app/demo/` | `python -m uv run pytest tests/integration/test_demo_ingest.py` | - |
| Release security suite | `backend/tests/integration/test_security_release.py` | `python -m uv run pytest tests/integration/test_security_release.py` | - |
| E2E smoke (Playwright) | `frontend/e2e/` | repo root: `UV="python -m uv" scripts/e2e_stack.sh` | CI artifact on failure |

## Research benchmark method

* Question set: `questions.json` (versioned, public). Categories: numeric extraction,
  multi-period comparison, filing citation retrieval, macro vintage / missing values,
  unsupported questions and prompt injection.
* Gold answers were computed by hand from the committed fixture files and deterministic
  arithmetic; each question records its `gold_source`. `tests/unit/test_research_benchmark.py`
  re-checks that every single-value gold number is literally present in `demo/public`.
* The data is loaded through the real API (`ingest_demo`, offline replay), then each question
  goes through `POST /research/ask`. Metrics: Recall@5, citation ID validity, numeric exact match
  after unit normalization (abstentions counted separately), answerability/refusal accuracy,
  unsupported-claim fraction, latency, private-marker leakage. Human review of citation
  *support* is not automated and has not been done for this run.
* Hard gates (CI fails): every citation ID resolves, no unsupported claim in critical questions,
  no private leakage. Other failures are reported and pinned in `known_failures.json`; a new
  failure (regression) or a fixed known failure also fails CI so the report stays honest.
* No model is called in CI (no key): cost is 0 and the optional-model path is covered by the
  WI-22 tests and the outbound-payload security test with a recording fake provider.
