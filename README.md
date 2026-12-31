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

Start from `.env.docker.production.example` in each repository: copy it to `.env.docker`, replace the `example.com` origins, fill the provider secrets it lists, then run `uv run python scripts/configure_docker.py` to generate the database passwords and the signing, screening link and proxy secrets. Then run `docker compose --env-file .env.docker up -d` to recreate the API, workers and voice agent. It covers:

- `FRONTDESK_ENVIRONMENT=production`
- `FRONTDESK_COMPOSIO_MODE=live`, `COMPOSIO_API_KEY` and `COMPOSIO_WEBHOOK_SECRET`
- `COMPOSIO_OUTLOOK_AUTH_CONFIG_ID` and `COMPOSIO_OUTLOOK_SHARED_AUTH_CONFIG_ID` for Outlook
- `APP_BASE_URL=https://<production domain>`
- `VOICE_AGENT_MODE=live` with the Plivo settings, `FRONTDESK_ATS_DIAL_ENABLED=true` and `VOICE_AGENT_DIAL_POLICY=any` so the agent dials every confirmed Indian mobile (`allowlist` dials only `VOICE_AGENT_TEST_NUMBERS`). The callback gateway must route `/plivo/machine/<attempt>` for voicemail detection.
- `FRONTDESK_MAIN_EMAIL`, the platform mailbox that sends signup codes and password reset links. Connect it once in the Composio dashboard:
  1. Open the Gmail auth config (or the Outlook one) and go to **Connected accounts**.
  2. Choose **Connect account** and sign in with the platform mailbox. Any user id works; the mailbox is found by its address.
  3. Set `FRONTDESK_MAIN_EMAIL=<that address>` in `.env.docker` and recreate the API with `docker compose --env-file .env.docker up -d frontdesk-api`.

  The API finds the active connected account whose address matches, never a workspace's own inbox, and prefers user id `frontdesk-platform` when several match. `docker compose run --rm frontdesk-api python scripts/connect_platform_mailbox.py check` prints the account it will use.
- `FRONTDESK_PROXY_SECRET` (32+ characters), the same value in the backend and frontend `.env.docker`. The web app sends the browser address with it so sign-in limits apply per address.

In production the API, workers and voice agent refuse to start when a provider is fake, the Composio key or webhook secret is missing, `FRONTDESK_MAIN_EMAIL` or the proxy secret is missing, the main email has no connected Composio mailbox (API only), or the app URL is not HTTPS.

### Sign-in protection

- New accounts confirm their email with a 6-digit code (10 minutes, 5 guesses, at most 5 codes per email per hour). Unverified accounts are sent back to the code step when they sign in.
- Password reset links are single use, expire after 30 minutes and sign the account out everywhere.
- Only failed sign-ins count: 10 per email and browser address, 50 per address and 100 per email in 15 minutes. Each address may create 5 accounts per hour.
- The API trusts `X-Frontdesk-Client-IP` only with the matching `X-Frontdesk-Proxy-Secret`. The web app takes the last `X-Forwarded-For` entry, so run it behind one reverse proxy that appends that header (for example nginx `proxy_add_x_forwarded_for`).
- A refresh token stays valid for 30 seconds after rotation and parallel refreshes receive the same new pair.

## Workers

Jobs live in PostgreSQL; Redis streams only carry pointers to them. Six queues keep slow work from delaying calls:

| Queue | Jobs | Consumer |
| --- | --- | --- |
| `intake` | JD indexing, CV matching | `intake-worker` |
| `transcript` | call transcript timing | `intake-worker` |
| `email_in` | mailbox polling and inbound email | `email-worker` |
| `email_out` | outreach, follow-ups and reminders | `email-worker` |
| `dial` | dialing and call reconciliation | `voice-agent` |
| `grade` | screening grades | `voice-agent` |

- The `scheduler` service relays due jobs to every queue and schedules mailbox polls. Only the process holding the Redis leader lock does this, so a second scheduler is a hot standby that takes over within 15 seconds.
- Each queue runs between a minimum and maximum of consumer threads. A thread is added while more entries wait than the running threads hold (`pool.scale_up queue=intake threads=3`), and a thread idle for `RECRUITMENT_WORKER_IDLE_SECONDS` retires down to the minimum (`pool.cool_down queue=intake threads=1`). Set the limits with `RECRUITMENT_WORKERS_<QUEUE>_MIN` and `_MAX` (defaults: intake 1–4, transcript 1–2, email_in 1–3, email_out 1–3).
- Each process allows 4 concurrent Sarvam calls and 4 concurrent Composio calls, whatever its thread count.
- The API, workers and voice agent run with a memory cap and no swap (`FRONTDESK_API_MEMORY` 1g, `FRONTDESK_INTAKE_WORKER_MEMORY` 1536m, `FRONTDESK_EMAIL_WORKER_MEMORY` 1g, `FRONTDESK_SCHEDULER_MEMORY` 384m, `FRONTDESK_VOICE_MEMORY` 1536m) and at most 512 processes each. A runaway document job is killed and restarted instead of exhausting the host; its lease expires and the job is retried.
- An entry that cannot run (malformed, or failing with an unexpected error) is logged, moved to `<stream>:dead` and acknowledged. A database or Redis outage leaves it pending for redelivery.
- The voice agent runs a dial pool of up to `VOICE_AGENT_MAX_CONCURRENT_CALLS` tasks (default 5, the Plivo channel limit) and a grade pool of `VOICE_AGENT_GRADE_WORKERS_MIN`–`_MAX` (default 1–3). A dial waits, without spending an attempt, while that many calls are dialing, ringing or connected.
- Run the voice agent as a single replica. Live call media sessions are held in its memory, and Plivo's callbacks must reach the process that dialed.

```powershell
docker compose --env-file .env.docker logs -f intake-worker email-worker scheduler
```

### Model and job settings

| Variable | Default | Effect |
| --- | --- | --- |
| `RECRUITMENT_PROFILE_MODEL` | `glm5.3-flash` | Sarvam model for extraction, document checks, matching assessments and email replies |
| `RECRUITMENT_GRADER_MODEL` | `glm5.3` | Sarvam model for the final CV–JD grade; each score records it |
| `RECRUITMENT_LLM_OUTPUT_TOKENS` | `8192` | Output cap for model calls that do not set their own (the grade allows 16384) |
| `RECRUITMENT_LLM_TIMEOUT_SECONDS` | `45` | Timeout for one Sarvam request |
| `RECRUITMENT_LEASE_SECONDS` | `300` | Lease on a running Phase 2 job, renewed every third of it; a crashed worker's job is picked up once it lapses |

A job is attempted 3 times (mail jobs 6) with doubling backoff. There is no spending cap: each call logs `phase2.model_usage` with its token counts, and Langfuse traces carry the same usage. The unused `RECRUITMENT_USAGE_RATES_INR`, `RECRUITMENT_USAGE_MONTHLY_BUDGET_INR`, `RECRUITMENT_CV_TOKEN_CEILING`, `RECRUITMENT_LLM_REQUEST_TOKENS`, `RECRUITMENT_LLM_PROVIDER`, `RECRUITMENT_LLM_BASE_URL`, `RECRUITMENT_LLM_API_KEY`, `RECRUITMENT_LLM_API_FORMAT`, `RECRUITMENT_LLM_OUTPUT_MODE`, `RECRUITMENT_OPENAI_API_KEY`, `RECRUITMENT_PROFILE_CHAT_DISABLE_THINKING`, `RECRUITMENT_GRADER_CHAT_DISABLE_THINKING` and `RECRUITMENT_MAX_JOB_ATTEMPTS` settings were removed and are ignored if still set.

Upgrading from `phase2-worker` and `screening-email-worker`: run `docker compose --env-file .env.docker up -d --build --remove-orphans`. The scheduler relays every queued job from the database to the new queues, so entries left in the old `files`, `email` and `screening` streams are not needed and can be deleted.

## Database

The single local PostgreSQL database contains 29 application tables in `frontdesk` and four LangGraph checkpoint tables in `ats_checkpoints`. The `public` namespace contains PostgreSQL extension objects.

On upgrade, the migration service migrates registered users, workspace memberships, retention settings and active authentication sessions into `frontdesk`. It removes the earlier recruitment tables after checking for unreconciled CVs, applications and job openings. Back up existing databases before upgrading. The existing local volume and document directory remain in use.

## Development

The backend contains feature modules under `src/recruitment/modules`, common services and identity models under `common`, settings under `core`, and database migrations under `database/frontdesk`. The standalone voice application is in `voice_agent`.

```powershell
uv sync --frozen
uv run python scripts/test_database.py start
uv run python scripts/check.py
uv run python scripts/test_database.py stop
```

Run checks only against the dedicated test database with fictional data. CI (`.github/workflows/ci.yml`) runs the same lint, format, type and test checks for the backend and `voice_agent` on pushes and pull requests to `development` and `main`; it prepares its PostgreSQL and Redis service containers with `scripts/test_database.py attach`. The security guard runs the base branch's `scripts/check_no_autorun.py` on pull requests; keep branch protection requiring code owner review so a pull request cannot change the workflow unreviewed. Use `docker compose --env-file .env.docker exec frontdesk-api python scripts/schema_status.py` to inspect the running schema.
