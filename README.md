# Brill IQ — full-stack foundation

Brill IQ now has a FastAPI API plus the responsive web UI. The app is connected to the backend for account creation/sign-in, material upload and extraction, generated questions, quiz publishing, public quiz links, answer submission, leaderboard ordering, instructor marks, disputes, and the provider-backed report/certificate routes.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env             # set a random JWT_SECRET before use
uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` and `http://localhost:8000/docs`. Local development defaults to SQLite and local `uploads/`; do not use those defaults for a public production deployment.

## Backend capabilities

- Password hashing (Argon2) and JWT sessions; Google OAuth; optional phone OTP via Twilio Verify.
- School workspaces, memberships, classes, open/approval join links and resettable join codes.
- DOCX paragraphs/tables and Word run-color signals; selectable PDF text and page references; TXT/Markdown/CSV.
- Source-grounded multiple-choice generation from materials: offline extractive question generation is the free default. Optional Ollama can use a locally hosted open model. Both paths return explanations and section/page references; instructors should review generated answers.
- Quiz create/update/public-read, email allowlists, per-attempt question shuffle, server-side scoring for single/multi-select, closing-date validation, automatic client submission, pass marks, score/time leaderboards, instructor reports, mark disputes and certificate issuance.
- SMTP result/certificate email jobs; a protected endpoint (`POST /api/internal/process-email-queue`) processes delayed mail. Use a trusted cron/worker with `Authorization: Bearer $CRON_SECRET` for scheduled deliveries.
- WhatsApp Cloud API certificate adapter with approved template support.

## Production configuration

1. Configure managed PostgreSQL in `DATABASE_URL`. Vercel's filesystem is ephemeral; SQLite is only for local development.
2. Configure object storage using Supabase Storage (`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_STORAGE_BUCKET`). Keep the service-role key on the server only.
3. Set a unique `JWT_SECRET`, `PUBLIC_APP_URL`, exact `CORS_ORIGINS`, and `CRON_SECRET`.
4. Google sign-in needs a Google OAuth Web client. Add `/api/auth/google/callback` as an authorized redirect URL and set its client ID/secret in server environment variables.
5. Phone OTP requires a Twilio Verify account. SMTP email requires a working SMTP relay. WhatsApp messages require a Meta Business app, access token, phone-number ID and an approved message template. Those services have their own account, compliance, quota and sometimes paid-use requirements.
6. Optional hosted generation needs a protected Ollama machine reachable by the API (`OLLAMA_URL`, `OLLAMA_MODEL`). Do not expose a model endpoint without network/auth protections. The offline fallback has no model-service cost.

`/.env` is ignored by Git. Never commit credentials. Set production values through Vercel's environment-variable settings.

## Vercel runtime requirements

- Do not deploy with SQLite. On Vercel, set `DATABASE_URL` to managed PostgreSQL before signup, login, quiz, class, or report routes are used. The API returns an explicit `setup_required` health state and HTTP 503 for database-dependent routes when this is missing; it does not silently create a temporary production database.
- Set `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, and `SUPABASE_STORAGE_BUCKET` for persistent material uploads. Vercel's `/tmp` storage is only a temporary fallback and is not used for saved production uploads.
- For Google sign-in set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI=https://brilliq-app.vercel.app/api/auth/google/callback`, `FRONTEND_URL=https://brilliq-app.vercel.app/`, `PUBLIC_APP_URL=https://brilliq-app.vercel.app`, and `COOKIE_SECURE=true` in Vercel's server-side environment settings. Add the callback URL as an authorized redirect in Google Cloud Console.
- Never commit `.env`. Use `.env.example` only as a placeholder template and keep `.env` ignored.

## Archive and account controls

- Creators can archive their own quizzes, materials, and classes. Workspace owners can archive any workspace item. Archived items are hidden from normal lists and public quiz links, and can be restored by the archiver or a workspace owner from Settings → Open archive.
- Account closure requires an email confirmation and, for password accounts, the current password. It archives content authored by the account, transfers owned workspaces to an active collaborator where possible, revokes the session, and anonymizes learner-identifying details on retained attempts and certificates. This is a soft archive/anonymization flow, not a legal guarantee of erasure from backups or third-party providers.

## Current integration limits

- `.doc` and PowerPoint extraction are not enabled. Scanned PDFs need OCR. DOCX colored text is flagged at paragraph level; selectable PDF text is extracted, but PDF font-color answer detection is not implemented.
- The local question generator is extractive and conservative, not a general-purpose trained LLM. Ollama is optional and not provisioned on Vercel.
- Delayed email jobs require an external scheduled caller for `/api/internal/process-email-queue`; the queue endpoint is implemented but no cron service is provisioned yet.
- Google OAuth, phone OTP, SMTP, WhatsApp and persistent object storage are adapters; they remain inactive until their secrets are added privately to server environment variables.
- A production database, provider secrets, GitHub remote and Vercel deployment permissions are still needed before this is a production deployment.
