# Wealth Intelligence — agent conventions

## Hard rules
- **Synthetic data only.** Never commit real statements, balances, account numbers, tokens or API keys. Fixtures are generated/synthetic and say so.
- **No network in tests.** Mock HTTP with `respx` (backend) / MSW or fetch stubs (frontend). Live provider tests are opt-in behind an env flag and skipped by default.
- **Money is `Decimal`**, never float. DB money `NUMERIC(24,8)`, quantity/rate `NUMERIC(28,12)`. API serializes decimals as strings, dates as ISO.
- Unknown/missing is never zero. Partial results carry coverage/missing_inputs.
- Posted journal entries are immutable; corrections are reversal + replacement.
- Research code never imports from or queries private-schema modules.

## Tooling (Windows host, Git Bash or PowerShell)
- Python 3.12 managed by uv. `uv` is **not on PATH**: always run it as `python -m uv ...` (e.g. `python -m uv sync`, `python -m uv run pytest`). The project pins `requires-python = ">=3.12"`; uv picks the installed 3.12 interpreter.
- Integration tests use **testcontainers** with `postgres:17-alpine` (already pulled; Docker Desktop is running). Mark them `@pytest.mark.integration`; share one session-scoped container + Alembic-migrated DB per test session. Never hardcode host ports.
- Book currency defaults to USD; workspace home/report currency USD or CRC. USD/CRC rate = CRC per USD.

## Git / PR workflow (multi-agent)
- Never work in the main checkout `d:/Repos/PersonalFinance` directly; it belongs to the orchestrator. Each task uses its own worktree at `d:/Repos/PersonalFinance/.worktrees/<task-id>` (e.g. `.worktrees/wi-04`) on branch `<task-id>-<short-slug>` created from `origin/main`.
- Always `cd` into your worktree first, and use paths inside it.
- Commit in small logical commits. No commit message with: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
- PR title: `WI-XX: <issue title>`. Body: summary, acceptance-criteria checklist from the blueprint with how each is met, test evidence, known limitations.Do not end PR bodies with `Generated with [Claude Code](https://claude.com/claude-code)` and do not add claude as contributor.
- Open unfinished work as a draft. If the PR changes `.github/workflows/`, wait for the `enable-auto-merge` check, then re-enable it under your own login with `gh pr merge <n> --disable-auto` followed by `gh pr merge <n> --squash --auto` (the built-in token may not merge workflow changes).
- Every PR needs the verdict of an agent that did not write it (status `agent-review`). When the code is ready, start the `pr-reviewer` agent with the PR number and the worktree path. If it fails the PR, fix the problems and ask again. A push that changes the diff needs a new review; an update from `main` keeps the verdict.
- Whoever opens a PR follows it until it is merged: fix failing checks, resolve review threads, and if `main` moved run `gh pr update-branch <n>` (auto-merge does not update an outdated branch; CI then runs again).
- Renaming, adding or removing a CI job in `.github/workflows/ci.yml` can require a ruleset change by the user; say so in the PR. `v*` tags cannot be moved or deleted once pushed.
- Don't modify files outside your task's scope except for wiring (router registration, nav links, deps). Keep shared files (`app/main.py`, `pyproject.toml`, `package.json`, `compose.yaml`) edits minimal to reduce conflicts.
