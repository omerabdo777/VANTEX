# VANTEX Trading Bot — GitHub + Docker deployment

This repository is designed to keep one application codebase for Docker-compatible hosts. The same `main.py`, `requirements.txt`, and `Dockerfile` are used on Nodaroo and Render. Hosting-specific settings are supplied as environment variables, not hardcoded into the Python code.

## Project files

- `main.py` — merged single-file VANTEX application.
- `requirements.txt` — pinned Python dependencies.
- `Dockerfile` — shared container build and startup definition.
- `render.yaml` — optional Render Blueprint configuration.
- `.env.example` — names and examples of environment variables; contains no real credentials.
- `.gitignore` — prevents local secrets, virtual environments, and generated files from being committed.
- `setup_database.sql` — fresh-install Supabase schema bundle.

## 1. Upload the project to GitHub

1. Create a new GitHub repository, for example `VANTEX-Trading-Bot`.
2. Upload the project files to the repository root (do not upload `__pycache__`, `.venv`, or a real `.env` file).
3. Confirm that `main.py`, `requirements.txt`, `Dockerfile`, and `render.yaml` are at the repository root.
4. Keep the repository private if preferred.
5. Never commit `BOT_TOKEN` or `SUPABASE_SERVICE_ROLE_KEY`. If a real secret was ever committed, rotate it immediately.

## 2. Required environment variables

Set these in the hosting provider's Environment Variables / Secrets panel:

- `BOT_TOKEN` — Telegram bot token.
- `ADMIN_ID` — Telegram administrator ID (default in this project: `7432609021`).
- `BOT_NAME` — `VANTEX Trading Bot`.
- `SUPABASE_URL` — project HTTPS URL.
- `SUPABASE_SERVICE_ROLE_KEY` — server-side Supabase service-role key. Keep it secret.
- `BOT_MODE` — use `polling` for the default Docker deployment.
- `PORT` — normally injected by the host; the container falls back to `8000` if absent.

Optional variables are documented in `.env.example`. Do not upload `.env.example` as a secret file and do not paste actual credentials into GitHub.

## 3. Deploy to Render

### Blueprint method

1. Push the files to GitHub.
2. Open Render Dashboard and choose **New → Blueprint**.
3. Connect GitHub and select the VANTEX repository.
4. Render reads `render.yaml` and builds the Dockerfile.
5. Enter the prompted secret values for `BOT_TOKEN`, `SUPABASE_URL`, and `SUPABASE_SERVICE_ROLE_KEY`.
6. Deploy, then inspect the service logs.
7. Test `https://YOUR-SERVICE.onrender.com/health` and then `/ready?deep=true`.

### Important Render Free limitation

Render Free web services spin down after 15 minutes without inbound traffic and may restart. A Telegram long-polling bot needs continuous background execution, so Render Free is suitable for trial/testing only and is not a dependable always-on host for this bot. For continuous operation, choose a non-sleeping paid Render instance or a Docker host whose plan guarantees continuous runtime. Do not assume periodic health checks will keep a Free service awake.

## 4. Deploy to Nodaroo

1. Use the same GitHub repository if the Nodaroo dashboard offers a GitHub/source-repository deployment option. Otherwise, upload the same project files through the deployment method provided by your Nodaroo account.
2. Select Dockerfile/container deployment and use the repository root as the build context.
3. Configure the required environment variables listed above in Nodaroo's environment/secrets settings.
4. Set `BOT_MODE=polling` unless you have a stable public HTTPS endpoint and intentionally configure webhook mode.
5. Confirm that the container starts and check `/health` and `/ready?deep=true` if Nodaroo exposes an HTTP URL.

Nodaroo's exact GitHub integration controls and plan limits must be confirmed in the current account dashboard; this repository does not assume an undocumented one-click integration.

## 5. Switching between hosts

The application code and database remain the same. To move from one host to another:

1. Stop the old running bot instance first.
2. Deploy the same GitHub commit on the new host.
3. Set the same required environment variables on the new host.
4. Start only one instance using this Telegram bot token in polling mode. Running two polling instances simultaneously can cause Telegram update conflicts.
5. Verify `/health` and `/ready?deep=true`.

Supabase is external to the hosting provider, so user and signal records remain in Supabase when you change hosts. The container filesystem should be treated as temporary; do not store persistent user data inside it.

## 6. Supabase database setup

`setup_database.sql` is a fresh-install schema bundle. Run it once in the SQL Editor of a new/empty Supabase project. Do not run it blindly over an existing database. Existing installations need the correct versioned migration path and a backup before schema changes.

Keep the historical archive bucket private. Historical archive is disabled by default.

## 7. Current application status and operating limits

- Signal engine is SHADOW-only; live signal publication is disabled.
- Automatic trade execution is disabled.
- No private exchange API keys are required.
- Ordinary unborrowed Spot is LONG-only. Spot Margin, leveraged Spot, and Spot borrowing are excluded. MVP Futures scope is USDT-M linear.
- Telegram, Supabase, Stars, AdsGram, and exchange connections still require live acceptance testing after deployment.

## 8. Validation performed for this portability update

The Python file is checked with `py_compile`. Dockerfile, Render Blueprint, Git ignore rules, and environment-variable template are reviewed for consistency. This does not constitute a live Render/Nodaroo deployment, a Docker image build, or a live Supabase/Telegram integration test.
