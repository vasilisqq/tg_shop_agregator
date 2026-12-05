FROM ghcr.io/astral-sh/uv:0.13.6 AS uv
FROM python:3.12-slim-bookworm AS deps

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-install-project --no-dev --extra catalog --python /usr/local/bin/python

FROM python:3.12-slim-bookworm

ENV PATH="/opt/venv/bin:$PATH" PYTHONPATH=/app/src PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
WORKDIR /app
COPY --from=deps /opt/venv /opt/venv
COPY src/worker ./src/worker
COPY storefront/public ./storefront/public
COPY bot/src/bot ./bot/src/bot
COPY alembic.ini ./
COPY alembic ./alembic
# The private local prompt file is mounted only into the worker.
RUN mkdir -p /app/src/worker/utils/ai /runtime/telegram /runtime/monitor
USER 10001:10001
CMD ["python", "-m", "worker.main"]
