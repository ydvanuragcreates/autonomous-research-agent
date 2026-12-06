# One image for both backend processes:
#   api:    uvicorn app.main:app      (RUN_ROLE=api)
#   worker: python -m app.worker      (RUN_ROLE=worker)
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"

# DejaVu fonts give PDF reports full Unicode (app/reporting/export.py).
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core fonts-dejavu-extra \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /usr/local/bin/uv

WORKDIR /app
# Dependencies first, so code changes do not re-install them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY config ./config
COPY migrations ./migrations
COPY app ./app

RUN useradd --system --uid 10001 --home-dir /app agent \
    && mkdir -p /data/workspace && chown agent /data/workspace
USER agent

ENV AGENT_WORKSPACE_DIR=/data/workspace \
    LOG_FORMAT=json
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
