# The documentation site, built from docs/ and served by the API at /help.
FROM node:22-slim AS help
WORKDIR /site/website
COPY website/package.json website/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY website ./
COPY docs /site/docs
RUN npm run build

# One image for every platform process; the command selects which one runs.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.6 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# Dependencies first, so code changes do not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY policies ./policies
COPY sources ./sources
COPY agents ./agents
RUN uv sync --frozen --no-dev \
 && mkdir /data && chown 10001:10001 /data
COPY --from=help /site/website/build ./website/build

USER 10001
