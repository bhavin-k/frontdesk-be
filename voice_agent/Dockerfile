FROM ghcr.io/astral-sh/uv:0.10.3 AS uv
FROM python:3.13-slim-bookworm

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app/voice_agent
ENV PATH="/app/voice_agent/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

COPY voice_agent/pyproject.toml voice_agent/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY voice_agent/src/ ./src/
RUN uv sync --locked --no-dev
COPY voice_agent/tests/fixtures/ ./tests/fixtures/
COPY database/frontdesk/ /app/database/frontdesk/
RUN useradd --create-home --user-group frontdesk \
    && install -d -o frontdesk -g frontdesk var/recordings var/acknowledgements

USER frontdesk
CMD ["voice-agent", "run", "--host", "0.0.0.0"]
