# Wealth Intelligence — agent conventions

The product spec is [docs/blueprint.md](docs/blueprint.md). Issue IDs (WI-01 … WI-24) refer to its section 11. When the spec and this file disagree on tooling, this file wins; on domain/finance rules, the spec wins.

## Hard rules
- **Synthetic data only.** Never commit real statements, balances, account numbers, tokens or API keys. Fixtures are generated/synthetic and say so.
- **No network in tests.** Mock HTTP with `respx` (backend) / MSW or fetch stubs (frontend). Live provider tests are opt-in behind an env flag and skipped by default.
- **Money is `Decimal`**, never float. DB money `NUMERIC(24,8)`, quantity/rate `NUMERIC(28,12)`. API serializes decimals as strings, dates as ISO.
- Unknown/missing is never zero. Partial results carry coverage/missing_inputs.
- Posted journal entries are immutable; corrections are reversal + replacement.
- Research code never imports from or queries private-schema modules.

## Tooling (Windows host, Git Bash or PowerShell)
- Python 3.12 managed by uv. `uv` is **not on PATH**: always run it as `python -m uv ...` (e.g. `python -m uv sync`, `python -m uv run pytest`). The project pins `requires-python = ">=3.12"`; uv picks the installed 3.12 interpreter.
- Backend lives in `backend/` (package `app`, `backend/pyproject.toml`, `backend/uv.lock`). FastAPI, Pydantic v2, SQLAlchemy 2 (typed ORM), Alembic, psycopg 3, httpx, respx, pytest, hypothesis, ruff, mypy.
- Backend checks (run from `backend/`): `python -m uv run ruff check .`, `python -m uv run ruff format --check .`, `python -m uv run mypy app`, `python -m uv run pytest`.
- Integration tests use **testcontainers** with `postgres:17-alpine` (already pulled; Docker Desktop is running). Mark them `@pytest.mark.integration`; share one session-scoped container + Alembic-migrated DB per test session. Never hardcode host ports.
- Frontend lives in `frontend/`: pnpm, Vite, React, TypeScript (strict), TanStack Query, React Router, Recharts, Vitest + Testing Library, ESLint. Checks: `pnpm install --frozen-lockfile`, `pnpm lint`, `pnpm typecheck`, `pnpm test --run`, `pnpm build`.
- API types: backend exports OpenAPI (`backend/scripts/export_openapi.py` → `frontend/src/api/openapi.json`), frontend generates `frontend/src/api/schema.d.ts` with `openapi-typescript` (`pnpm gen:api`). Regenerate and commit both when you change API contracts.
- Alembic: the WI-02 migration creates the whole logical schema. Add a new revision only when truly needed; before merge make sure `alembic heads` shows exactly one head (rebase and re-point `down_revision` if not).
- Book currency defaults to USD; workspace home/report currency USD or CRC. USD/CRC rate = CRC per USD.

## Git / PR workflow (multi-agent)
- Never work in the main checkout `d:/Repos/PersonalFinance` directly; it belongs to the orchestrator. Each task uses its own worktree at `d:/Repos/PersonalFinance/.worktrees/<task-id>` (e.g. `.worktrees/wi-04`) on branch `<task-id>-<short-slug>` created from `origin/main`.
- Always `cd` into your worktree first, and use paths inside it.
- Commit in small logical commits. End every commit message with: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
- PR title: `WI-XX: <issue title>`. Body: summary, acceptance-criteria checklist from the blueprint with how each is met, test evidence, known limitations. End PR bodies with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
- All PRs are opened by the same GitHub account, so `gh pr review --approve/--request-changes` is not possible: reviewers leave findings with `gh pr comment`.
- Merge with `gh pr merge <n> --squash --delete-branch` only after a review approves and checks pass.
- `main` is protected by a GitHub ruleset with no bypass: PR only, squash only, no force-push, review threads resolved, and `backend`, `frontend`, `eval`, `e2e`, `secret-scan`, `compose-smoke` all green on an up-to-date branch. Never edit, disable or work around rulesets or repo settings; if one blocks you, report it to the user.
- If `main` moved, run `gh pr update-branch <n>` and wait for CI again. `gh pr merge <n> --squash --auto` is allowed only once the review has approved: GitHub does not wait for a review, and auto-merge does not update an outdated branch.
- Renaming, adding or removing a CI job in `.github/workflows/ci.yml` can require a ruleset change by the user; say so in the PR. `v*` tags cannot be moved or deleted once pushed.
- Don't modify files outside your task's scope except for wiring (router registration, nav links, deps). Keep shared files (`app/main.py`, `pyproject.toml`, `package.json`, `compose.yaml`) edits minimal to reduce conflicts.
