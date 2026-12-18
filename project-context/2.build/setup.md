# Phase 2 Setup Log

Scope: project setup only for Phase 2 (hosted database and public API). No application code was written. See `project-context/4.phase2/persistence.md` for decisions.

## Dependencies added

Recorded in `requirements.txt` and `pyproject.toml`:

| Package | Purpose |
|---|---|
| `SQLAlchemy>=2.0,<3.0` | ORM and database access for SQLite and Postgres |
| `alembic>=1.13,<2.0` | Versioned schema migrations |
| `psycopg[binary]>=3.2,<4.0` | Postgres driver for Neon |
| `firebase-admin>=6.5,<7.0` | Validate Firebase Auth ID tokens |

The LLM providers (Groq primary and Gemini fallback for synthetic fixtures only) are reached through CrewAI's existing LiteLLM support, so no extra package was added. GitHub Models was retired on July 30, 2026.

Verification: installed into a fresh `.venv` with `python -m pip install -r requirements.txt`; `pip check` reported no broken requirements, and `sqlalchemy`, `alembic`, `psycopg`, `firebase_admin`, and `crewai` all import. The first attempts hit network timeouts from PyPI; retrying with `--default-timeout 120 --retries 5` succeeded.

## Environment variables added to `.env.example`

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY`, `GROQ_MODEL`, `GROQ_BASE_URL` | Primary LLM (Groq Free) |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | Fallback for synthetic fixture runs only |
| `DATABASE_URL` | SQLite by default; Neon Postgres URL for the hosted API |
| `FIREBASE_PROJECT_ID`, `FIREBASE_CREDENTIALS` | Firebase Auth token validation |
| `DAILY_RUN_LIMIT` | Global runs per day (starts at 20) |
| `USER_DAILY_RUN_LIMIT` | Runs per user per day (starts at 3) |

`OPENAI_*` variables remain as the Phase 1 legacy provider. The model names are starting values and must be confirmed against each provider's current free-tier catalog.

## Repository hygiene

`.gitignore` now excludes `*.db`, `*.sqlite3`, and Firebase service-account JSON files, in addition to the existing `.env` rules.

## Manual steps for the owner (not automated)

1. Create a Neon project and copy its connection string into `DATABASE_URL`.
2. Create a Firebase project, enable E-mail/Password sign-in with e-mail verification, and generate a service-account key.
3. Create a Groq API key; optionally create a Gemini API key for synthetic fixture runs only.
4. Create the API host account (Render) and store the secrets in its secret store, never in the repository.

## Not done in this step

- Models, migrations, queue, auth, quota, and API versioning (owned by @backend.eng).
- `docker-compose.yml` is unchanged because the hosted database needs no local container.
- Deployment configuration (owned by @devops.eng).
