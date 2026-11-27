# Internal company workspace

This implementation extends the existing FastAPI/PostgreSQL worker and Next.js app. It uses the existing frontend components and theme. The workspace is for internal hiring in India: IST dates, INR salaries and internal usage estimates. It does not include customer subscriptions, payments, agency billing or referral rewards.

## Implemented workflows

- Independent applications for the same candidate across jobs; safely shared CV files.
- Hiring stages with allowed transitions, revision checks, change reasons and history.
- Candidate notes, tags, talent pools and company dictionaries.
- Admin, manager, recruiter and viewer permissions, enforced by API checks and PostgreSQL policies. Job-specific member assignment is not implemented.
- Published careers pages with versioned consent and up to five questions, exact-answer scoring, CV uploads and source attribution.
- Job description and interview question drafts using the configured text AI provider, with explicit fake-mode labels.
- Versioned job question libraries, internal interview scheduling in IST, working-hour/conflict checks, rescheduling, cancellation and immutable interviewer scorecards.
- Eight-section CV ranking with versioned weights, frozen inputs, source-page evidence, worker retries, human review and JSON export. Missing evidence produces an explicitly partial assessment; fake mode never invents an AI score.
- Company alerts with per-user read receipts. Ranking automation rules, offers, candidate comparison and job sharing links were removed on 2026-11-26; their database tables remain.
- Current retained hiring analytics, CSV export and company-wide search.
- Plain-text email templates, recipient/content preview, explicit send confirmation, queued delivery and candidate email preferences. Worker checks suppress blocked recipients and changed recipient addresses. Opt-outs also stop unsent legacy screening messages.
- Monthly recorded authoring/ranking usage and optional operator-configured INR cost estimates. These exclude CV extraction, checklist matching, screening, failed attempts and provider billing adjustments. They are not an invoice or a hard spending limit.

## Job detail workspace

Opening a job now defaults to its Candidates tab. The existing theme surrounds a summary card with status, careers visibility, saved featured flag, department, location, INR salary range, created time, job code and headcount. Edit, share, upload and status controls use the existing APIs. Overview retains job configuration, publication settings, ranking weights, mailbox information and upload processing. The featured flag is an internal marker, not external job-board promotion.

The candidate query is tenant-scoped and filters retained applications for this opening. Search, stage/source/location/score/experience/alert filters, sorting and pagination run on the server. The UI offers configurable columns, table/cards/pipeline views, current-page selection, CSV export and talent-pool actions. Cards and pipeline explicitly show only the current page. Row actions open the selected application profile, authenticated CV, ranking evidence and question drafting, copy email, add to a pool or reject with an audit reason. Question drafting is stage-gated and labels simulated provider output.

Scores require a completed real ranking for the current job revision and CV version. Missing, fake or outdated rankings do not produce a numeric score. Source labels use recorded intake attribution; uploaded records without attribution say Upload / other. Location appears only when present in the stored profile. LinkedIn posting is not connected. Changing the featured flag increments the job revision, so existing rankings become outdated under the current conservative revision policy.

Validation covered server filtering, ordering, pagination, literal search escaping, tenant isolation and retention, plus browser search beyond page one, filters, columns, all three views, bulk pool membership, application deep links, clipboard, CV access, question drafting, ranking display, rejection, featured persistence, pause/continue and mobile overflow. Edit, share and upload dialogs were checked without sending messages or invoking external providers. This change needs no additional schema migration; activation of the existing company-workspace migrations remains deferred.

## Candidate detail workspace

The candidate detail page includes an application selector, editable LinkedIn link, tags, explicit stage actions, recorded hiring milestones, four summary cards and eleven tabs: Overview, Resume Insights, AI Phone Screening, Questions, Video & Transcript, Assessment, Activity Log, Candidate Details, Candidate Report, Applied Jobs and CV History. The overview uses retained ranking evidence and an authenticated original-resume preview. Rankings for an earlier CV/job revision are marked outdated; fake-mode rankings never populate the overview score.

The read-only detail-context endpoint validates candidate ownership and the selected retained application. It returns current job questions, interview question snapshots, human scorecards and email screening coordination. Live AI phone calls, video recording and transcription remain unavailable. Moving to interview stage does not schedule a meeting or mark it completed.

Reports export loaded candidate/application evidence as escaped HTML or JSON. HTML can be printed to PDF; this is not a dedicated PDF rendering service. Browser checks covered all eleven tabs, application switching, fake-score suppression, reject/reopen, mobile layout and generated report content. Automated Chrome canceled even a minimal plain-text download, so disk-save verification remains a local browser limitation.

## One company email for every job

Mailbox connections are company-wide. No job selection is required at connection time. One non-disconnected connection is permitted per company, including pending connections. A replacement becomes available after disconnect finishes. OAuth and Gmail IMAP intake use this same company scope.

New email CVs are scanned and profiled once. Jobs active when the message arrived receive separate application-processing jobs, each with its own matching snapshot. CV content and the parsed profile are reused. Paused jobs are excluded according to their intake periods. New jobs can be assigned later through the candidate's Applications tab. When no job was active, the candidate stays available in the company pool without an invented job assignment.

Source attachments retain links to every job copy. Expiring the shared intake copy does not remove another application's CV or email source history. Duplicate intake and processing retries do not create duplicate applications. A later message with the same retained CV can add it to newly eligible jobs without reparsing it.

SMTP is configured once for this single-company deployment and is used for all job-related outgoing messages. Use the same account as the connected IMAP inbox. Mailbox credentials for inbox intake and the existing screening pilot are encrypted in PostgreSQL. The standalone SMTP settings do not replace that encrypted mailbox connection.

## Database upgrade

Revisions `0019` through `0030` are required. Revision `0030` permits explicit, audited recruiter rejection/reopening while preserving the direct rejection guard. API readiness checks the workspace tables. Stop old API/worker processes before upgrading, retain a backup, then restart the API, worker and frontend together. Do not run a new worker against the old schema.

Set `RECRUITMENT_MIGRATION_DATABASE_URL` locally to the **schema-owner connection for the same database** as the four restricted application connections. Never put the URL in chat or commit it. Existing restricted API/auth/worker/dispatcher accounts cannot perform schema upgrades.

From the backend folder:

```powershell
# Read-only preflight. This intentionally does not use .local/test-database.json.
.venv\Scripts\python.exe scripts/upgrade_company_workspace.py
# Apply after the preflight passes and the old services are stopped.
.venv\Scripts\python.exe scripts/upgrade_company_workspace.py --apply
```

The helper verifies database targets, checks for running worker leases and checks for companies with multiple active mailbox connections. If a company has several existing inboxes, select one and finish disconnecting the others before the upgrade. Historical disconnected connections are retained. Existing job bindings become company-wide; existing CV/job histories are preserved.

Old single-member companies receive an administrator during revision `0021`. For an old company with several members and no administrator, explicitly choose an existing member:

```powershell
.venv\Scripts\python.exe scripts/bootstrap_company_admin.py --tenant COMPANY_UUID --user MEMBER_UUID
```

This bootstrap only works when the company has no administrator. It does not replace role management in the app.

## SMTP and IMAP setup

The backend reads these exact SMTP names from its private `.env`:

```dotenv
RECRUITMENT_SMTP_HOST=smtp.gmail.com
RECRUITMENT_SMTP_PORT=587
RECRUITMENT_SMTP_USERNAME=your-company-address
RECRUITMENT_SMTP_PASSWORD=your-app-password
RECRUITMENT_SMTP_FROM_EMAIL=your-company-address
RECRUITMENT_SMTP_FROM_NAME=Hiring team
RECRUITMENT_SMTP_SECURITY=starttls
```

Generic `SMTP_USER`/`SMTP_PASSWORD` names are not runtime settings. STARTTLS and certificate validation are required on port 587; implicit TLS is supported through `tls` and port 465. Secrets are never returned by readiness endpoints. SMTP acceptance is not proof of inbox delivery; ambiguous DATA outcomes require review and are not blindly retried.

Connect the account through **Integrations → Company email connection** and confirm Inbox to collect new messages. For the locally supplied Gmail credentials, the optional bootstrap script reads these inputs without putting a password on the command line:

```dotenv
IMAP_HOST=imap.gmail.com
IMAP_PORT=993
IMAP_USER=your-company-address
IMAP_PASSWORD=your-app-password
```

```powershell
.venv\Scripts\python.exe scripts/connect_company_email.py --tenant COMPANY_UUID --user ADMIN_UUID
# Add --activate to confirm Inbox and queue collection of new messages from now onward.
```

`IMAP_*` entries are inputs to this bootstrap helper, not automatic runtime mailbox connections. The helper requires an existing company admin/manager and refuses to replace a different active connection. A successful verification creates `needs_configuration`; activation starts only new-mail collection. It does not send email. An existing connection's password should be updated through the app's reconnect form.

Gmail IMAP remains the existing development/testing adapter. Production mode currently requires the configured OAuth intake adapters; production IMAP support has not been added. Outgoing company SMTP and the legacy email screening pilot are separate workflows. The latter remains opt-in through `RECRUITMENT_SCREENING_TEST_TENANT_ID`; it schedules a human call, not a live AI phone call.

## Internal cost estimates

Optional configuration:

```dotenv
RECRUITMENT_USAGE_RATES_INR={"your-model":{"input_inr_per_million":100,"output_inr_per_million":400}}
RECRUITMENT_USAGE_MONTHLY_BUDGET_INR=5000
```

The numbers above illustrate the format; enter your provider's actual rates. Missing rates remain unpriced. Updating rates reprices the displayed IST calendar month. Budget indicators are advisory. No provider prices or exchange rates are fetched automatically.

## Deployment status and remaining work

The new migrations and workflows have been exercised against an isolated PostgreSQL database with fictional data. The user's current project database has **not** been migrated or connected to a new inbox, as requested. SMTP and IMAP TLS authentication were verified separately without sending email or reading message contents. Restart running services after changing their environment.

This is not full Haira parity. Real AI voice calls, LiveKit/video interviews, WhatsApp messaging, calendar/job-board/ATS publishing, general campaign automation, auth reset/verification email, member invitation email, candidate self-service privacy requests, job-level access scopes, comprehensive provider cost accounting and production rollout remain separate work. Ranking PDF, a general operations console and persistent resumable bulk uploads are also not implemented. Existing placeholders do not represent live integrations.

Publish public careers endpoints behind deployment-level abuse controls. Production service delivery and capacity still need verification with the chosen accounts and hosting environment.
