# Frontdesk backend

Frontdesk runs the recruiting workflow from PDF/DOCX uploads and email intake through CV–JD matching, recruiter approval, screening outreach, booking and Pipecat voice screening.

## Docker setup

Use one private `.env.docker` per repository. Save the Sarvam API key in the backend file and run `uv run python scripts/configure_docker.py` once to generate the local configuration. Then start the two repositories in separate terminals.

```powershell
# Backend
docker compose --env-file .env.docker up -d --build --wait --remove-orphans

# Frontend
docker compose --env-file .env.docker up -d --build --wait
```

Open the frontend on port 3100. Backend readiness is available at `http://127.0.0.1:8000/health/ready` and voice readiness at `http://127.0.0.1:8080/readyz`.

Use Settings → Integrations to connect Gmail or Outlook through Composio. Registration and sign-in use Frontdesk's own email and password authentication. See [operations](docs/phase2-operations.md) for live callbacks and Langfuse settings.

### Production checklist

Set these in the production `.env.docker`, then run `docker compose --env-file .env.docker up -d` to recreate the API, workers and voice agent:

- `FRONTDESK_ENVIRONMENT=production`
- `FRONTDESK_COMPOSIO_MODE=live`, `COMPOSIO_API_KEY` and `COMPOSIO_WEBHOOK_SECRET`
- `COMPOSIO_OUTLOOK_AUTH_CONFIG_ID` and `COMPOSIO_OUTLOOK_SHARED_AUTH_CONFIG_ID` for Outlook
- `APP_BASE_URL=https://<production domain>`
- `VOICE_AGENT_MODE=live` with the Plivo settings

In production the API, workers and voice agent refuse to start when a provider is fake, the Composio key or webhook secret is missing, or the app URL is not HTTPS.

## Database

The single local PostgreSQL database contains 26 application tables in `frontdesk` and four LangGraph checkpoint tables in `ats_checkpoints`. The `public` namespace contains PostgreSQL extension objects.

On upgrade, the migration service migrates registered users, workspace memberships, retention settings and active authentication sessions into `frontdesk`. It removes the earlier recruitment tables after checking for unreconciled CVs, applications and job openings. Back up existing databases before upgrading. The existing local volume and document directory remain in use.

## Development

The backend contains feature modules under `src/recruitment/modules`, common services and identity models under `common`, settings under `core`, and database migrations under `database/frontdesk`. The standalone voice application is in `voice_agent`.

```powershell
uv sync --frozen
uv run python scripts/test_database.py start
uv run python scripts/check.py
uv run python scripts/test_database.py stop
```

Run checks only against the dedicated test database with fictional data. Use `docker compose --env-file .env.docker exec frontdesk-api python scripts/schema_status.py` to inspect the running schema.
