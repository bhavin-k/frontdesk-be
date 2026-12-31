# Frontdesk operations

## Local stack

Use the two Docker Compose commands in the [README](../README.md). The backend runs PostgreSQL with pgvector, Redis, the document scanner and converter, FastAPI, the file and email workers, and the voice agent.

The `migrate` service initializes a fresh database or upgrades the shared schema. Before upgrading a database from the older architecture, take a private PostgreSQL backup. Existing CVs, opening revisions, matches, screening history, email records and documents in the shared schema are retained.

## Recruiting workflow

- Upload up to 30 PDFs or DOCX files, with a 10 MB limit per file and optional additional context.
- The file worker validates, screens, parses, and indexes documents. New CVs search published JDs and newly published JDs search indexed CVs.
- Grades above 75% enter recruiter review. Recruiters can also shortlist manually with a reason.
- The email worker receives Composio events and polls supported mailboxes for incoming applications and replies, preserving candidate thread identifiers.
- After HR releases screening, missing details are collected and the booking link is sent when the question bank is ready. The voice agent uses the scheduled booking and consent to perform the call and saves screening results.

## Provider configuration

Set `RECRUITMENT_SARVAM_API_KEY` in the private backend `.env.docker`. Clef screens documents, GLM-5.3 Flash extracts details and assesses role alignment, GLM-5.3 grades finalists at high effort, and EmbeddingGemma 2 provides 768-dimensional embeddings padded to 1,536 for the existing pgvector columns.

Keep `FRONTDESK_COMPOSIO_MODE=fake` and `VOICE_AGENT_MODE=fake` for simulated delivery and calls. For live delivery, configure `COMPOSIO_API_KEY`, `COMPOSIO_WEBHOOK_SECRET` and `FRONTDESK_COMPOSIO_MODE=live`. Connect Gmail or Outlook in Settings → Integrations.

Configure the public callback domain using `NGROK_AUTHTOKEN` and `VOICE_AGENT_PUBLIC_ORIGIN`. The callback profile routes signed Composio webhooks and Plivo traffic to their respective services.

```powershell
docker compose --env-file .env.docker --profile public-callbacks up -d --build --wait --remove-orphans
```

## Trace Phase 2 and voice screening in Langfuse

Set `RECRUITMENT_LANGFUSE_PUBLIC_KEY`, `RECRUITMENT_LANGFUSE_SECRET_KEY` and `FRONTDESK_LANGFUSE_URL` in the backend `.env.docker`. The local Langfuse address from Docker defaults to `http://host.docker.internal:3000`. Recreate the API, workers and voice service after changing these values.

The file workflow records validation, extraction, embedding, retrieval and grading observations. Email and voice workflows provide their respective traces, conversation context and outcomes.

## Candidate privacy and retention

- A "not interested" or unsubscribe reply that matches a candidate only by sender address, not by an existing email thread, is not applied. HR gets a "Candidate may have withdrawn · confirm" alert to confirm or dismiss in the HR inbox. Replies in the original thread still withdraw automatically.
- Gmail SPAM and TRASH and Outlook Junk Email and Deleted Items are ignored.
- A candidate can withdraw call consent from their booking link, also after the call, and HR can record a withdrawal received another way. Both delete the transcript, call trace and answer quotes and hide the recording at once.
- The scheduler purges candidates whose retention date has passed and who have no shortlisted, screening, screened or interview application. It erases their contact details, CV text and files, email content, transcripts and recordings, and keeps anonymous scores for reports. It runs at start-up and then daily, in batches of 50, and also removes the files of any deleted CV or recording.
- Set `FRONTDESK_RETENTION_PURGE` (`RECRUITMENT_RETENTION_PURGE` outside Docker) to `enforce` to erase, `log` to only log how many candidates are due, or `auto` (default) to enforce in production and only log elsewhere. Only the scheduler mounts the recordings volume writable.

## Inspect the database and workers

```powershell
docker compose --env-file .env.docker exec frontdesk-api python scripts/schema_status.py
docker compose --env-file .env.docker logs -f intake-worker email-worker scheduler
```

The database contains one shared application schema and a separate LangGraph checkpoint schema.
