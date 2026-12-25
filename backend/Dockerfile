# syntax=docker/dockerfile:1.7
# One image for both the API and the worker (different commands, same package).
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"
WORKDIR /srv/backend

FROM base AS deps
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

FROM base AS runtime
RUN groupadd --system --gid 10001 wi \
 && useradd --system --uid 10001 --gid wi --home-dir /srv/backend --shell /usr/sbin/nologin wi
COPY --from=deps /opt/venv /opt/venv
COPY --chown=wi:wi app ./app
COPY --chown=wi:wi migrations ./migrations
COPY --chown=wi:wi alembic.ini ./alembic.ini
USER wi
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=2).status == 200 else 1)"]
# API by default; the worker overrides the command with `python -m app.jobs.worker`.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
