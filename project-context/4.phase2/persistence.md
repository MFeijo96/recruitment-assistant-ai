# Phase 2: Hosted Database and Public API (Zero Cost)

Status: Planned. This document defines scope, decisions, and open questions for Phase 2. No application code has been written yet.

## 1. Goal

Move the Recruitment Assistant from a local, in-memory MVP to a public API backed by a hosted database, to be consumed by a future mobile app. **Every component must run at no monetary cost.**

## 2. Current state

- Run state lives in memory (`src/recruitment_assistant/api.py`) and is lost on restart.
- Only one run executes at a time.
- The LLM is the OpenAI API (`OPENAI_API_KEY`), which is paid.
- The API surface is `POST /api/runs`, `GET /api/runs/{run_id}`, and `GET /healthz`, with no authentication.

## 3. Decisions

| Area | Decision |
|---|---|
| Database | Neon Postgres free tier, shared by all clients |
| Dev and tests | SQLite, selected via `DATABASE_URL` |
| Data layer | SQLAlchemy 2.x and Alembic migrations |
| LLM | Groq Free as the primary provider; do not configure a paid fallback |
| Quota exhausted | The API returns a clear error (for example HTTP 429 with a friendly message) that the mobile app displays |
| LLM fallback | Gemini free tier only for runs using synthetic fixtures. Do not send user-supplied or web-researched candidate data to Gemini Free because Google may use free-tier content to improve products |
| Authentication | Firebase Auth (Spark plan) with e-mail sign-in for now, requiring verified e-mail addresses and password recovery; the API validates the Firebase ID token, rejects unverified e-mails, and ties runs to the user id. Other methods (Google, Apple) may be added later |
| Quota | Global daily limit set by the `DAILY_RUN_LIMIT` environment variable (starting at 20, to be tuned after measuring real consumption); a per-user ceiling (for example 3 per day) is recommended |
| Concurrency | Persistent queue stored in the database |
| Users | Initially only the project owner and one other developer; the API is public but not open to a general audience yet |
| Data | Real candidate profiles allowed, with consent and manual deletion by the user at any time |
| Retention | Indefinite, with manual deletion by the user at any time |
| LGPD review | Deferred to a later stage and must be done before any wider release |
| API hosting | Render (Hugging Face Spaces as plan B); confirm free-tier memory and hour limits first |
| Card on file | No credit card may be required for any service |

## 4. Requirements

- No paid plan and no credit card for any component.
- Python 3.11 and FastAPI compatible.
- Versioned schema migrations.
- Database selectable by one `DATABASE_URL` variable.
- HTTPS-only public API, versioned as `/api/v1`.
- Secrets (`DATABASE_URL`, GitHub token, Firebase credentials) kept in the host's secret store, never in the repository or the mobile app.
- Run endpoints reject unauthenticated requests.
- Reports remain advisory; recruiters make all decisions.

## 5. Options considered

Free-tier limits change often. Confirm them on each provider's site before implementing.

### 5.1 Database

| Option | Free offer (approx.) | Notes |
|---|---|---|
| **Neon (chosen)** | ~0.5 GB, scale-to-zero | Real Postgres, no card, cold start after idle |
| Supabase | ~500 MB | Pauses after about 1 week of inactivity |
| Turso | Several GB | Weaker SQLAlchemy fit |
| MongoDB Atlas M0 | 512 MB | Data is relational |
| SQLite | Unlimited, local | Used for development and tests only |

### 5.2 LLM

| Option | Notes |
|---|---|
| **Groq Free (chosen)** | OpenAI-compatible API and published per-model limits; payment method is required only to upgrade from Free |
| Gemini free tier | Synthetic-fixture fallback only; Google may use prompts and responses to improve products |
| GitHub Models | Retired July 30, 2026; no longer available |
| OpenRouter free models | Candidate fallback; availability changes often |
| OpenAI | Paid; no longer the default |

CrewAI connects to these providers through LiteLLM. The GitHub Copilot subscription is a development tool and is not an LLM backend for the application.

### 5.3 API hosting (no card)

| Option | Notes |
|---|---|
| Render (free web service) | No card, deploys from GitHub, sleeps after ~15 minutes idle with a slow first request |
| Hugging Face Spaces (Docker) | No card, runs the project `Dockerfile`, sleeps when idle |
| Google Cloud Run | Excluded: requires a billing account with a card |
| Fly.io | Excluded: usually requires a card |
| Vercel and Netlify | Unsuitable: long background runs |

### 5.4 Authentication

Firebase Auth was chosen over Supabase Auth, custom JWT, embedded API keys, and anonymous device login.

## 6. Proposed data model (initial)

- `users`: id (Firebase uid), created_at
- `runs`: id, user_id, status (`queued` | `running` | `completed` | `failed`), created_at, started_at, finished_at, error
- `job_briefs`: id, run_id, requirements, created_at
- `candidate_profiles`: id, run_id, source (`fixture` | `user` | `web`), content
- `reports`: id, run_id, markdown, created_at
- `consents`: id, user_id, version, accepted_at
- `usage_daily`: date, runs_count (global quota counter)

All tables carry timestamps, foreign keys with indexes on `run_id` and `user_id`, and support deletion of all data for a user.

## 7. Work plan

| # | Task | Owner |
|---|---|---|
| 1 | Update PRD and SAD with persistence, public API, auth, queue, and privacy requirements | @product-mgr, @system.arch |
| 2 | Add dependencies (`sqlalchemy`, `alembic`, `psycopg[binary]`, Firebase token validation) and record in setup.md | @project.mgr |
| 3 | Add `DATABASE_URL`, Groq and Firebase variables to `.env.example` | @project.mgr |
| 4 | Implement models, migrations, and a repository layer replacing the in-memory registry | @backend.eng |
| 5 | Configure Groq as primary, restrict Gemini fallback to synthetic fixtures, and return a friendly error when quotas are exhausted | @backend.eng |
| 6 | Implement the persistent run queue and mark stale `running` runs as failed on startup | @backend.eng |
| 7 | Add Firebase token validation, the global daily quota, rate limiting, and `/api/v1` versioning | @backend.eng |
| 8 | Add consent capture and user data export and deletion endpoints | @backend.eng |
| 9 | Provision Neon and Firebase, choose the API host, and configure secrets | @devops.eng |
| 10 | Tests: SQLite-based repository tests, restart persistence, auth, quota, and queue | @qa.eng |
| 11 | Security and LGPD review of the public endpoint, PII handling, and quota-abuse scenarios | @security.eng |
| 12 | Update the deploy runbook, user guide, and README | @devops.eng |

## 8. Acceptance criteria

- A completed run can be fetched after a backend restart.
- Switching between SQLite and Postgres only requires changing `DATABASE_URL`.
- The API runs against hosted Postgres and is reachable over HTTPS from outside the local network.
- Unauthenticated requests to run endpoints are rejected.
- When the daily LLM quota is exhausted, the API returns a clear, documented error and the run is not lost.
- Concurrent submissions are queued and processed one at a time.
- A user can delete all of their data.
- Migrations apply on a clean database with one command.
- Tests pass without provider credentials.
- No paid service or credit card is required.

## 9. Risks and mitigations

- **Indefinite retention vs. the ~0.5 GB free limit:** storage will eventually fill. Monitor size and store compact text only. With only two initial users this is low risk, but retention must be revisited before a wider release.
- **Real personal data on free tiers:** Groq retains inference content only in limited operational cases according to its data policy; Gemini Free may use submitted content to improve Google products, so it is limited to synthetic fixtures. The LGPD review is deferred; it must be completed (consent text, privacy policy, legal basis, retention) before opening the app to other users. Manual deletion by the user remains required.
- **Quota sharing:** a global quota lets one user exhaust the day for everyone. Add the per-user ceiling before opening the app to more users.
- **Free-tier changes:** avoid provider-specific features and keep SQLite for tests.
- **Cold starts and sleeping hosts:** the app already polls run status; the mobile client must tolerate a slow first request.
- **LLM quality and limits:** free models may be less accurate than GPT-4o. Re-run the safety-oriented report checks after switching.

## 10. Open questions

- Which free-tier memory and hour limits apply to Render for a CrewAI workload? Confirm before deploying.
- What is the real LLM quota consumption per run on Groq, to tune `DAILY_RUN_LIMIT`?
- LGPD review (consent text, legal basis, final retention) is deferred and tracked as a pre-release gate.
