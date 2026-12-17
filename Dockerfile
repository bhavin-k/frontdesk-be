FROM ghcr.io/astral-sh/uv:0.10.3 AS uv
FROM python:3.13-slim-bookworm

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src/ ./src/
RUN uv sync --locked --no-dev --no-editable

COPY alembic.ini ./
COPY alembic/ ./alembic/
COPY config/ ./config/
COPY database/ ./database/
COPY scripts/ ./scripts/
COPY voice_agent/src/voice_agent/prompts/*.md ./voice_agent/src/voice_agent/prompts/
RUN useradd --create-home --user-group frontdesk \
    && install -d -o frontdesk -g frontdesk /app/.local
USER frontdesk
