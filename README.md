# Frontdesk backend

FastAPI and a background worker run CV intake, job matching, and recruiter review. PostgreSQL stores business data, applications, and jobs.

The [internal company workspace guide](docs/company-workspace.md) covers the new hiring modules, organization roles and historical database migrations. It also identifies integrations that are not implemented yet. The project database upgrade is deferred; use the explicit project upgrade helper in that guide when ready.

## What works today

- Business accounts, recruiter access, and job openings with versioned requirements.
- CV uploads and configured Gmail or Outlook intake, with duplicate detection, Sarvam visual transcription for PDF, Word, JPEG and PNG files.
- A role-agnostic CV profile and one fit result per opening that was active when the CV arrived.
- Recruiter Select and Reject decisions, with configurable retention for candidate data.
- An opt-in email scheduling pilot for one test business. Recruiters can review screening threads and bookings in **Screening calls**.

## How the worker runs

The API handles authenticated requests and queues work in PostgreSQL. Run the worker as a separate process to sync mailboxes, process CVs, and run retention jobs. The worker records results and retries temporary failures.

## Run both repositories with Docker

Use one private `.env.docker` in each repository. From the backend folder, run
`uv run python scripts/configure_docker.py` after saving the Sarvam key in its
`.env.docker`. The script prepares matching settings for a sibling `frontdesk-fe`
checkout. Use `--frontend <path>` for a different checkout location. If the two files
are already prepared, start the backend and then the frontend.

```powershell
# Backend repository
docker compose --env-file .env.docker up -d --build --wait

# Frontend repository, in a second terminal
docker compose --env-file .env.docker up -d --build --wait
```

The backend stack runs PostgreSQL, Redis, the API, the workers, document services,
and the Pipecat Flows voice agent. The voice agent shares PostgreSQL and Redis with
the API. Check `http://127.0.0.1:8080/readyz` for voice readiness. Keep
`VOICE_AGENT_MODE=fake` for local tests without a carrier.

Configure optional [Langfuse tracing for voice screening and Phase 2](docs/phase2-operations.md#trace-phase-2-and-voice-screening-in-langfuse).

## Folder structure

```text
src/recruitment/
  app.py      FastAPI application and route registration
  modules/    Feature-owned routes, controllers, models, schemas and services
  common/     Shared API helpers, database models and services
  ports/      Interfaces for providers and the job queue

  jobs/       Worker dispatch and job handling
  core/       Settings and shared backend utilities
  prompts/    AI prompt templates
  assets/     Tokenizer data
alembic/      Database migrations
scripts/      Local startup and maintenance commands
tests/        Backend checks and fictional fixtures
docs/         Configuration guides and architecture decisions
docker/       Document gateway configuration
```

## Run locally

Install Python 3.13 and uv 0.10.3, then start Docker. From the backend folder, run the API in one terminal.

```powershell
uv sync --frozen
uv run python scripts/test_database.py start
uv run python scripts/migrate.py upgrade
uv run python scripts/dev.py api
```

From the same folder, start the worker in a second terminal.

```powershell
uv run python scripts/dev.py worker
```

Open the [API docs](http://127.0.0.1:8000/docs). On a fresh checkout, this setup uses a disposable database and fake providers. Use fictional CVs.

Use `.env.example` to configure live services. [AI setup](docs/ai-configuration.md) Â· [Mailboxes and document services](docs/phase2-operations.md)

## Screening email

Sign in to Frontdesk, create an organization, and use **Settings → Integrations → Connect Gmail** to authorize the recruiting inbox. A Google sign-in uses the app's Google OAuth client. The Gmail connection uses Composio, and it can sign in to a different account.

The Docker default captures screening emails locally. For live replies, configure the project's signed Composio V3 webhook to reach `/api/v1/webhooks/composio`, and set `COMPOSIO_API_KEY`, `COMPOSIO_WEBHOOK_SECRET`, and `FRONTDESK_COMPOSIO_MODE=live` on the backend. Upload CVs and JDs directly in Bulk Match.

After HR releases screening, Frontdesk asks for missing details in the existing thread. The booking email is sent after the details are complete and HR publishes the question bank. Both Frontdesk and the voice agent use the local Docker PostgreSQL database.

## Public screening callbacks

Add `NGROK_AUTHTOKEN` and set `VOICE_AGENT_PUBLIC_ORIGIN` to the ngrok HTTPS domain in the backend `.env.docker`. Start the backend with the callback profile.

```powershell
docker compose --env-file .env.docker --profile public-callbacks up -d --build --wait
```

The tunnel forwards the Plivo answer, status, and audio stream routes to the voice agent. It also forwards `/api/v1/webhooks/composio` to FastAPI. Use that URL for the Composio V3 trigger-message subscription and place its signing secret in `COMPOSIO_WEBHOOK_SECRET`. Start the `GMAIL_NEW_GMAIL_MESSAGE` trigger for an inbox already connected before webhook setup.

For a live call test, set `VOICE_AGENT_MODE=live` and `FRONTDESK_ATS_DIAL_ENABLED=true` after configuring Plivo credentials and the opted-in test numbers. Keep `APP_BASE_URL` set to the frontend origin.
