# Cortex Engine Deployment

## Goal
Keep the app online 24/7 and keep live data (news/stocks) updated even when your laptop is off.

## Local commands
- Run API:
  - `python run_api.py`
- Run background updater:
  - `python run_worker.py`
- Run smoke test:
  - `powershell -ExecutionPolicy Bypass -File .\scripts\smoke_test.ps1`
  - optional model path: `powershell -ExecutionPolicy Bypass -File .\scripts\smoke_test.ps1 -IncludeChat`

## Environment variables
- `LOCAL_ONLY`: `true` (default) keeps all prompts, documents and memory on this machine: the LLM is local Ollama and web search is forced off. Set `false` only for hosted mode.
- `LLM_PROVIDER`: `ollama` (default) or `openai`. `openai` requires `LOCAL_ONLY=false`; the combination `LOCAL_ONLY=true` + `openai` is a startup error.
- `LLM_MODEL`: optional model override (default `qwen4:35b-a3b` for Ollama, `gpt-4o-mini` for OpenAI). Ollama cloud models (`*:cloud`, `*-cloud`) are refused.
- `OLLAMA_BASE_URL`: default `http://127.0.0.1:11434`; must be a loopback address when `LOCAL_ONLY=true`.
- `OLLAMA_NUM_CTX` (default `32768`), `OLLAMA_TIMEOUT` (seconds, default `180`).
- `ATTACHMENT_MAX_CHARS`: how much of each attached file the model is shown (default `24000` when `LOCAL_ONLY=true`, `16000` in hosted mode). All files together share 48,000 characters, or this value if larger, and with Ollama also whatever fits in `OLLAMA_NUM_CTX`. The model is told how much was left out of any cut file.
- `OPENAI_API_KEY`: required only in hosted mode (`LOCAL_ONLY=false`, `LLM_PROVIDER=openai`).
- **Render (hosted mode):** `render.yaml` sets `LOCAL_ONLY=false` and `LLM_PROVIDER=openai`. If the Render service is not synced from the Blueprint, set both in the dashboard, or the service starts in local mode, binds only `127.0.0.1`, and the deploy fails.
- `HOST`: API bind host in hosted mode (default `0.0.0.0`). **Ignored when `LOCAL_ONLY=true`**: `run_api.py` then always binds `127.0.0.1`.
- `PORT`: API port.
- `UVICORN_RELOAD`: `false` for production.
- `LIVE_UPDATE_ENABLED`: `true`/`false`. Unset defaults to **off** when `LOCAL_ONLY=true` (zero outbound traffic) and on in hosted mode; set `true` to opt in locally (fetches the configured stock symbols and RSS feeds, no user text).
- `LIVE_UPDATE_INTERVAL_SECONDS`: refresh interval (default `300`).
- `STOCK_SYMBOLS`: comma-separated stock list, e.g. `AAPL,MSFT,SPY`.
- `NEWS_FEED_URLS`: optional comma-separated RSS feeds.
- `WEB_SEARCH_PROVIDER`: `auto`/`multi` uses provider routing, `duckduckgo` forces legacy DDG-only mode, `disabled` turns web search off.
- `WEB_SEARCH_PROVIDER_PRIORITY`: comma-separated provider order, default `brave,tavily,ddg,wikipedia`.
- `BRAVE_SEARCH_API_KEY`: optional primary live search provider.
- `TAVILY_API_KEY`: optional primary live search provider.
- `DB_PATH`: database file path (`~` is expanded). Default: `~/.cortex-engine/cortex.db` when `LOCAL_ONLY=true`, `/var/data/gpt_project.db` on Render, otherwise `gpt_project.db` in the repo. The API and worker use the same default.
- `CREATOR_EMAIL`: your creator/admin email for unlimited access. Never commit it; set it in `.env` or the Render dashboard, **together with `CREATOR_PASSWORD`**: with only the email set, whoever registered that address first gets creator access.
- `CREATOR_PASSWORD`: at least 8 characters. The account is created or updated from it at startup, and changing it ends that account's sessions, so change the password here and not in the app. Required for deterministic creator login in production. If omitted, creator login depends on the existing stored password hash and cannot be auto-healed on deploy.
- `CREATOR_BOOTSTRAP_SECRET`: optional legacy bootstrap secret. Recommended to keep set but unused for normal login.
- `PASSWORD_RESET_DEV_MODE`: leave `false` in production. The browser should not expose direct email reset when this is off.
- `STRIPE_SECRET_KEY`: Stripe secret API key (`sk_live_...` in production).
- `STRIPE_WEBHOOK_SECRET`: webhook signing secret for `/billing/webhook`.
- `STRIPE_PRICE_PRO5_ID`: Stripe Price ID for your $5 plan.
- `STRIPE_PRICE_PRO10_ID`: Stripe Price ID for your $10 plan.
- `APP_BASE_URL`: public app URL, used for Stripe success/cancel redirects.

## Secret safety
- Never commit `.env` or API keys to git.
- Rotate keys immediately if they appear in terminal screenshots or logs.

## Render deployment
This repo includes `render.yaml` with:
- `trent-gpt-web` (FastAPI web service with embedded updater enabled)
- Persistent disk mounted at `/var/data`
- Database path pinned to `/var/data/gpt_project.db` (survives redeploys/restarts)

## Important production note
SQLite is fine for local/single-machine deploys. For multi-service cloud deployments, use a shared database (Postgres) instead of local SQLite files.

If separate web + worker containers run without a shared database, they will not share one SQLite file reliably.
The default `render.yaml` avoids this by running updates inside the web service process (`RUN_UPDATER_IN_API=true`).

For current deployment stability, keep API + updater in one web service and use the mounted Render disk.
This preserves users, sessions, conversations, and memory across deploys.

## Billing setup (Stripe)
- Checkout endpoint: `POST /billing/checkout` (requires login).
- Webhook endpoint: `POST /billing/webhook` (configure in Stripe Dashboard).
- Recommended webhook events:
  - `checkout.session.completed`
  - `customer.subscription.created`
  - `customer.subscription.updated`
- Bank payouts are configured in Stripe Dashboard:
  - `Settings -> Business -> Bank accounts and scheduling`.

## Recommended production architecture
- Web service: FastAPI (`run_api.py`)
- Optional dedicated worker: updater (`run_worker.py`) only if using shared DB
- Shared data store: Postgres
- Optional cache: Redis
