# Brill IQ deployment checklist

## 1. Deploy the current source

Use the files in `Brill-IQ-Production-Fixes.zip` and update the `main` branch of `chairmantruth/brill_iq`. Do not upload `.env`; keep `.env` ignored. The Vercel project must deploy this repository and its latest `main` commit.

## 2. Configure Vercel environment variables

Set these in Vercel Project Settings → Environment Variables. Apply to Production and Preview as appropriate. Never commit or share their values.

- `DATABASE_URL`: managed PostgreSQL connection string. SQLite is for local development only.
- `JWT_SECRET`: long, random, unique secret.
- `PUBLIC_APP_URL`: `https://brilliq-app.vercel.app`
- `FRONTEND_URL`: `https://brilliq-app.vercel.app/`
- `CORS_ORIGINS`: `https://brilliq-app.vercel.app`
- `COOKIE_SECURE`: `true`
- `CRON_SECRET`: a new random value; rotate the value that was previously exposed in the public `.env` commit.
- For persistent material uploads: `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, and `SUPABASE_STORAGE_BUCKET`.

The app now responds to `/api/health` without crashing if PostgreSQL is missing and reports `ready: false`; account and data endpoints return a configuration-specific 503 until PostgreSQL is configured. It does not use a temporary SQLite database on Vercel.

## 3. Enable Google sign-in

Create/configure a Google OAuth Web client. Add this exact authorized redirect URI:

`https://brilliq-app.vercel.app/api/auth/google/callback`

Then set these Vercel variables:

- `GOOGLE_CLIENT_ID`
- `GOOGLE_CLIENT_SECRET`
- `GOOGLE_REDIRECT_URI=https://brilliq-app.vercel.app/api/auth/google/callback`

The Google buttons remain disabled until the API reports OAuth as configured. Email/password signup uses the database and does not depend on Google OAuth.

## 4. Validate

After deployment, verify:

- `GET https://brilliq-app.vercel.app/api/health` returns JSON with `ready: true` and `database: postgres`.
- `GET https://brilliq-app.vercel.app/api/auth/config` returns `google_oauth: true` once Google credentials are configured.
- Create an instructor account, sign in, create a quiz, and confirm it remains after reload.
- Test quiz/material/class archive and restore, and account closure, in a test workspace first.

Email, Twilio phone verification, WhatsApp delivery, and hosted AI generation remain inactive until their provider settings are configured.
