"""Grounded, public-only research answers (WI-22, blueprint section 8).

Pipeline: :mod:`.parser` (typed request) -> :mod:`.evidence` (structured facts/observations
or full-text filing chunks, deterministic :mod:`.calculations`) -> :mod:`.template`
(deterministic answer) and, only when explicitly enabled, :mod:`.provider` (optional model)
whose strict JSON output is checked by :mod:`.validate`. :mod:`.service` orchestrates and
persists ``research_run`` + ``citation`` rows.

Research code never imports private-schema modules (``tests/unit/test_research_boundary.py``).
"""
