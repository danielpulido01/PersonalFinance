# ADR 006: Public-only research, LLM off by default

- Status: Accepted (WI-19, WI-20, WI-21, WI-22, WI-23)
- Date: 2026-12-26

## Context

The research assistant answers questions about public companies and macro series. Sending
personal financial data to an external model would break the local-first promise (ADR 003),
and a model that computes or invents numbers is not acceptable for financial facts.

## Decision

* **Public data only.** Research reads SEC EDGAR submissions and XBRL company facts, indexed
  filing text (Postgres full-text search) and FRED observations with vintages, all stored in the
  `research` schema. Research code never imports private-schema modules or queries `private`
  (`tests/unit/test_research_boundary.py`). Questions about the owner's own finances abstain.
* **Deterministic first.** The pipeline is parser -> evidence (structured facts, observations,
  filing chunks) -> deterministic calculations -> template answer
  (`app/research/assistant`). Every claim cites evidence ids that resolve to stored facts or
  chunks. When the evidence does not support an answer the assistant **abstains**.
* **Optional model, off by default.** `WI_RESEARCH_LLM_ENABLED=false`. When enabled (with an
  API key), the model only receives the public evidence packet, must return strict JSON, and its
  claims are validated against the supplied evidence ids; numbers still come from the
  deterministic calculations. Token caps and a daily budget limit cost.
* **Egress is explicit.** Live requests go only to SEC (with the owner's descriptive
  `WI_SEC_USER_AGENT` and a rate limit), FRED (owner's key), IBKR Flex (pinned hosts) and the
  optional model. Demo, CI and the benchmark use the offline replay (`WI_PUBLIC_REPLAY_DIR`), so
  nothing goes to the network.
* Filing HTML is untrusted: it is stored and rendered as text, never executed, and instructions
  inside it are ignored (injection fixtures in the benchmark).

## Consequences

* Research benchmark v1 (31 questions) runs model-free in CI with 100 % valid citations, no
  unsupported claims and no private leakage; three known failures are pinned
  (`docs/evaluation/results.md`).
* The outbound-payload test asserts that nothing private reaches the model provider
  (`tests/integration/test_security_release.py`).
* Answers are limited to what the deterministic templates support; open-ended analysis needs the
  optional model and is still bounded by the evidence.
* A separate least-privileged database role for research code is not implemented yet; the
  boundary is enforced in code and tests (threat model, residual risks).
