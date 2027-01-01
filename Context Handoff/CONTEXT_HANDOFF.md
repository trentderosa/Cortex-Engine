# Cortex Engine — Coding Agent Handoff

> **This is the single, continuously updated handoff** (see root `CLAUDE.md`). Read it at the
> start of every session; update it after every completed task or commit. Sections 0 and 0.1
> are verified against the checkout; sections 1–8 below came from earlier chat history and are
> kept for context, with corrections noted in 0.1.

## 0. Product direction (locked 2026-12-26)

Cortex Engine is a **local-first, privacy-first AI project workspace**: Projects with
persistent memory, uploaded documents, and clean citations, powered by local models through
Ollama (default `qwen4:35b-a3b`), so sensitive data never leaves the machine unless the user
explicitly enables an external API or web search.

- Local-only mode is the default. No silent fallback to OpenAI or to web search
  (Brave/Tavily/DDG/Wikipedia) when the local model fails: return a clear error.
- Hosted LLMs and web search are explicit, visible, per-user opt-ins; each message records the
  `provider`/`model` that produced it.
- This **resolves the "privacy / local-only unspecified" question** in sections 5 and 8.
- The Ollama backend landed in PR #2 (section 0.3). Render stays on OpenAI as an explicit hosted mode.
- Coding team: Claude = Lead/Architect/final Reviewer; local Ollama `qwen4:35b-a3b` workers
  via `scripts/local_team.py --role coder|tester|reviewer` (**live 2026-12-26**; invocation in
  root `CLAUDE.md` section 3).

## 0.2 Local team: `scripts/local_team.py` (live)

```sh
~/.venvs/cortex-engine/bin/python scripts/local_team.py --role reviewer \
  --task "<brief>" --files cortex_engine/core/llm_wrapper.py
git diff | ~/.venvs/cortex-engine/bin/python scripts/local_team.py --role reviewer --task "<brief>" --diff
```

Read-only; talks only to `http://127.0.0.1:11434` (proxies ignored, no redirects); refuses
Ollama cloud models (by name and via `/api/show` `remote_host`); refuses secret/database files
including symlinks and diff hunks; refuses prompts that would overflow `--num-ctx`; temperature
0.1. Tested by `tests/test_local_team.py` (80 tests, mocked transport, no network; full suite 92 passed). Reviewer
subagent's first pass (REQUEST CHANGES: 6 blocking + 5 minor findings, then a diff-path-with-spaces hole on re-review) all fixed.

**Smoke test (2026-12-26)**: `--role reviewer` on `cortex_engine/core/llm_wrapper.py`, asked for
every OpenAI-cloud assumption. Result: **41.0s elapsed, prompt 1,783 tok @ 409 tok/s, output
2,253 tok @ 74 tok/s, model load 6.2s** (cold). Re-run after hardening (warm): **23.0s, prompt
1,806 tok @ 2,471 tok/s, output 2,037 tok @ 91.5 tok/s**, same findings. Full output (run 1):
`Context Handoff/local-team-runs/2026-12-26-reviewer-llm_wrapper.md`.

Claude's verification of Qwen's findings:
- **Correct:** hard `openai` import (l.6); `OPENAI_API_KEY` required or `ValueError` (l.14-16);
  `OpenAI()` client with no `base_url` → api.openai.com (l.17); Chat Completions call shape and
  OpenAI exception types in retries; OpenAI streaming chunk format; `gpt-image-1` image
  generation has no Ollama equivalent; OpenAI `image_url` vision shape (Ollama native uses
  `images: [base64]`); `load_dotenv(override=True)` at import.
- **Wrong:** "qwen4 may not be a vision model". `/api/show` lists `vision` in its capabilities.
- **Speculative:** its "callers that break" table was guessed (it saw only one file); e.g.
  `conftest.py` does not construct `LLMWrapper`.
- **Missed (found by Claude in callers):**
  - `cortex_engine/api.py:73` builds `LLMWrapper` at import, so the whole app fails to start
    without `OPENAI_API_KEY`.
  - `api.py:21` imports OpenAI exception types; `api.py:1478-1484`, `1724-1730`, `1770-1776`
    catch them. `cli.py:3` likewise.
  - `config.py:9` `DEFAULT_MODEL = "gpt-4o-mini"`; frontend `index.html:830-833` hard-codes
    four GPT models in the model selector.
  - **Privacy:** `config.py:21` `ALWAYS_WEB_SEARCH` defaults to **true** and
    `WEB_SEARCH_PROVIDER` defaults to `multi` (Brave → Tavily → DDG → Wikipedia), so every user
    question is currently sent to external search. `chat_service.py:952,963,990,1126` log the
    query text.
  - `llm_wrapper.chat()` returns a canned "I couldn't generate a full answer" string on empty
    output, hiding failures from callers.

## 0.3 Design: Ollama local-only backend (approved 2026-12-26; all 3 commits landed)

1. **Config** (`config.py`): `LOCAL_ONLY=true` (default), `LLM_PROVIDER=ollama|openai`
   (default `ollama`), `OLLAMA_BASE_URL=http://127.0.0.1:11434` (must be loopback when
   `LOCAL_ONLY`), `OLLAMA_NUM_CTX`, `DEFAULT_MODEL=qwen4:35b-a3b`. `LOCAL_ONLY` + `openai` is a
   startup error, never a silent switch. When `LOCAL_ONLY`, web search defaults to `disabled`
   and `ALWAYS_WEB_SEARCH` to false.
2. **`llm_wrapper.py`**: keep the public `LLMWrapper` methods (`chat`, `chat_stream`,
   `analyze_image`, `generate_image`) so callers barely change; pick ONE backend at startup:
   - `OllamaBackend`: httpx (`trust_env=False`) to native `/api/chat`; `stream:false` for
     `chat`, NDJSON for `chat_stream`; `options.temperature`, `num_predict`=max_tokens,
     `num_ctx`; `think:false`; vision via `images:[base64]`; `generate_image` raises
     "not available in local-only mode".
   - `OpenAIBackend`: today's code with a lazy `openai` import, only when
     `LOCAL_ONLY=false` and `LLM_PROVIDER=openai`.
   - No cross-backend fallback, no canned success text on empty output.
   - Native API over the OpenAI-compatible `/v1` endpoint: per-request `num_ctx` control (the
     RAG prompts are long) and no `openai` SDK dependency in local mode.
3. **Errors**: `LLMError` → `LLMUnavailable` (Ollama down → 503 "Local model isn't running"),
   `LLMTimeout` (504), `LLMModelMissing` (`ollama pull …`), `LLMUnsupported` (400). Replace the
   OpenAI exception blocks in `api.py`/`cli.py`; the OpenAI backend maps its errors into these.
4. **Models**: `/models` lists installed Ollama models (`/api/tags`); frontend selector is filled
   from `/models` instead of the hard-coded GPT list.
5. **Logging**: search/chat logs record lengths and IDs, not query or message text.
6. **Tests** (local `tester` drafts, Claude reviews): app imports and `/chat` works with no
   `OPENAI_API_KEY` (mocked Ollama transport); a socket guard proves zero non-loopback
   connections in local-only mode, including for questions that would trigger search; Ollama
   down → 503, OpenAI client never constructed, search never called; `generate_image` → clear
   400; `LOCAL_ONLY`+`openai` → startup error; caplog shows no message text.
7. **Commits**: (a) config + backends + errors + tests; (b) api/cli error handling + search
   defaults + logging; (c) `/models` + frontend selector. Per-user opt-in toggles and per-message
   `provider`/`model` columns follow with the DB-migration work.

**Decisions (Trent, 2026-12-26):** native `/api/chat`; Render stays as opt-in hosted mode
(`LOCAL_ONLY=false`, `LLM_PROVIDER=openai`) with `LOCAL_ONLY=true` + Ollama as the strict default;
image generation disabled in local-only mode (400); thinking off by default (per-message toggle
later). Workflow for all 3 commits: Qwen (`--role coder|tester`) drafts, Claude reviews/tightens/
applies, pytest, then Qwen `--role reviewer` + the `reviewer` subagent check the final diff.

### Commit 1 status: config + backends + errors + tests

- `cortex_engine/core/config.py`: `load_dotenv(override=False)` moved here (shell env wins; skipped
  when `CORTEX_SKIP_DOTENV=1`, which `tests/conftest.py` sets). `LLMSettings` +
  `resolve_llm_settings(env)` (pure): `LOCAL_ONLY` (default true), `LLM_PROVIDER` (default
  ollama), `LLM_MODEL`, `OLLAMA_BASE_URL` (loopback-only in local mode; no credentials/path/
  query), `OLLAMA_NUM_CTX` (32768), `OLLAMA_TIMEOUT` (180). `LOCAL_ONLY=true`+`openai` and Ollama
  cloud models are startup errors. `DEFAULT_MODEL` now `qwen4:35b-a3b` by default.
  **Web search is forced off in local-only mode** (`resolve_web_search_settings`): provider
  disabled, Brave/Tavily keys ignored, `ALWAYS_WEB_SEARCH` false. Hosted mode unchanged.
- `cortex_engine/core/llm_wrapper.py`: `LLMError` hierarchy (status code + fixed user message;
  upstream text only in `.detail`), `OllamaBackend` (native `/api/chat`, `/api/show` cloud guard
  before any prompt, NDJSON streaming with cut-off / empty detection, vision via `images`,
  `generate_image` → 400, context-full warning with counts only), `OpenAIBackend` (lazy import,
  old retry behaviour, errors mapped), `LLMWrapper` facade with the same public methods. One
  backend, no fallback.
- **Pre-existing leak fixed** (found by the reviewer subagent): `chat_service.py` fetched news
  (Google News RSS with the full question), market data (Yahoo/Stooq) and weather/geocoding
  (open-meteo with the location) via its own `requests.get`, bypassing the search tool, even with
  search disabled. Now `ChatService(local_only=...)` (default from config) blocks `_http_get`
  (raises `ExternalFetchBlocked`; every caller already falls back to local data) and discards any
  search tool in local-only mode. `tests/test_local_only_network.py` asserts zero outbound calls
  for news/market/weather/sports questions through `ask` and `ask_stream`.
- `cortex_engine/jobs/updater.py` (stock symbols + RSS feeds) was still outbound after Commit 1.
  **Resolved in Commit 2:** off by default in local-only mode.
- `render.yaml` sets `LOCAL_ONLY=false`, `LLM_PROVIDER=openai`; `DEPLOYMENT.md` documents the
  new variables.
- Tests: `tests/test_llm_backend.py` (Qwen drafted ~100 tests; Claude fixed 3 wrong ones,
  replaced 3 that didn't prove the show-guard, added ~70 more) + `tests/test_local_only_network.py`.
  Suite: **286 passed** (also in reverse file order).
  Mutation checks: no-op'ing `_ensure_model` fails 9 guard tests; re-enabling search under
  local-only fails the privacy test.
- Live check against real Ollama: `chat` 0.5s, streaming OK, vision answered "red" for a red
  PNG, `generate_image` 400, cloud model refused, missing model → `ollama pull` hint. App imports
  and builds the Ollama backend with **no `OPENAI_API_KEY`**.
- Qwen timings this commit: coder + tester drafts in parallel, ~122s each (86–90 tok/s,
  ~10k output tokens each); reviewer passes ~26s.

### Commit 2 status: error handling, log privacy, zero outbound by default

- **Live updates**: `LIVE_UPDATE_ENABLED` now defaults to off when `LOCAL_ONLY=true` and on in hosted
  mode (`resolve_live_updates_enabled`). Setting it to `true` is the explicit opt-in. The API
  scheduler, the standalone worker and `/health` all read the same value. An unparseable value stops
  startup.
- **Google Fonts removed** from `web/index.html`: opening the UI made the browser contact Google.
  System fonts are the fallback, in hosted mode too. A test fails if the page references an external host.
- **Errors**: `api.py`/`cli.py` no longer import `openai`. `/chat`, `/image`, `/upload` and
  `/knowledge` map `LLMError` to its status code and `user_message`. Unexpected chat errors give a
  generic 503 and log only the exception type.
- **Streaming**: `/chat/stream` failures send `event: error` with `{detail, status, partial}`, no
  `done`, and nothing is saved. The UI keeps partial text and shows the error under it. One
  non-streaming retry happens only for an empty or generic failure before any token was shown.
- **Logs**: `chat_service.py`/`search_tool.py` log lengths and exception types, not text; validation
  errors log field locations and types only.
- `/health` also reports `local_only`, `llm_provider`, `llm_model`, `live_updates_enabled`.
- **Tests**: `tests/test_commit2_errors.py` (Qwen drafted, Claude fixed and extended); suite **350
  passed**. Reintroducing each bug (question text in logs, raw validation errors, unmapped
  `/knowledge`, scheduler ignoring the flag, external font link) makes a test fail.
- **Live checks**: real Ollama stream OK; missing model gives a clean error in the UI; a browser page
  load plus a failed chat made requests to `127.0.0.1` only.
- **Reviews**: Qwen APPROVE; `reviewer` subagent REQUEST CHANGES (unmapped `/knowledge`, a
  validation-log test that could not fail), then APPROVE after fixes. The font removal was reviewed
  separately and approved.

**Known gaps:**
- Auth and account log lines include the user's email address. (Exception text in crash logs: fixed in
  the wrap-up commit.)
- If a follow-up regeneration fails after a full answer was streamed, that answer is not saved.
- Rate limits (429) have no tests. FastAPI's `/docs` page loads its assets from a CDN when opened.
- Stripe calls remain, only if billing is configured and the user starts checkout or billing.

### Commit 3 status: local model menu, web search hidden, browser-verified chat

**Run it locally:** see "Wrap-up commit status" below.

- **`GET /models`** returns `{models, default, provider, local_only}`. Ollama: installed models from
  `/api/tags`, minus cloud names, `remote_host`/`remote_model` entries and embedding-only models, each
  then passed through `_ensure_model` (the guard used before chat). Ollama down → 503. Hosted: the
  four GPT models plus a configured `LLM_MODEL`.
- `SUPPORTED_MODELS` is gone. `_resolve_model` rejects cloud names (400) before a conversation is
  created. Conversation titles use the chat's selected model, so a second model isn't loaded.
- **UI**: the model menu comes from `/models`; old saved GPT choices are ignored; it retries on send
  if loading failed. The web-search toggle starts hidden and shows only when `/health` reports hosted
  mode with search on.
- **Location** is no longer requested in local-only mode: browsers resolve it through an online service.
- **Tests**: `tests/test_commit3_models.py` (Qwen drafted, Claude corrected); suite **395 passed**;
  7 of 7 mutations caught.
- **Browser check** with real `qwen4:35b-a3b`: answer, follow-up using context, and restore after
  reload. All page requests went to `127.0.0.1:8000`; the server's connections, sampled every ~0.2s,
  were all loopback.
- **Reviews**: `reviewer` subagent APPROVE, its small fixes applied. Qwen REQUEST CHANGES: its main
  finding (toggle stays on if `/models` fails) was wrong, since the toggle starts off and only
  `/health` turns it on.

**Known gaps:** no automated browser tests for the menu and toggle. The Weather/Stocks/AI News
starter chips still show; without web access they answer that live data can't be confirmed.

### Wrap-up commit status: creator access, unlimited local use, .pptx, safe crash logs, local defaults

**Run it locally** (from the repo root, with Ollama running), then open http://127.0.0.1:8000:

```sh
~/.venvs/cortex-engine/bin/python run_api.py
```

- Local-only mode always binds `127.0.0.1` (`HOST` is ignored) and stores data in
  `~/.cortex-engine/cortex.db`, outside the OneDrive-synced repo. `DB_PATH` overrides that. Data in the
  old database file in the repo folder is not moved.
- This loads `.env`. A `LOCAL_ONLY=false`, `DB_PATH` or `LIVE_UPDATE_ENABLED=true` line there changes
  these defaults. `CORTEX_SKIP_DOTENV=1` ignores the file.

**What changed**
- **Creator access** already existed: `CREATOR_EMAIL` + `CREATOR_PASSWORD` (8+ characters), in `.env`
  locally and in the Render dashboard (`render.yaml` has both as `sync: false`). Never commit the
  values. Set both: with only the email, whoever registered it first gets creator and admin access.
  New: if the stored password differs from `CREATOR_PASSWORD`, that account's sessions are ended.
  Change the password through the env var, since the app reapplies it at startup.
- **Local-only mode** has no hourly prompt or image cap, signed in or not. Billing buttons are hidden
  and billing endpoints return 400. The 60-requests-per-minute limiter still applies.
- **`.pptx`**: `core/pptx_text.py` (standard library) reads titles, body, groups, tables and speaker
  notes in deck order, with size, slide-count and XML safety limits. Not read: charts, SmartArt and
  text inside pictures. Old `.ppt` files get a "save as .pptx" message.
- **Crash logs**: `core/safe_logging.py` replaces tracebacks with exception types and code locations on
  the app, chat, search, `uvicorn.error` and `asyncio` loggers.

**Checks**: suite **450 passed**. A deck made with `python-pptx` extracted correctly. A forced database
error under real uvicorn logged no message text. Sidebar checked in a browser. The `reviewer` subagent
found a denial-of-service in the slide parser (under 1 KB of nested XML used 37s of CPU) and an asyncio
log leak; both fixed with tests. Qwen's drafts needed rewriting (its parser read no text from real
decks), and its review findings did not hold up.

### Attachment limit status: whole files reach the model, cuts are announced (superseded by section 0.7)

`cortex_engine/core/attachments.py` (new) decides how much of each file goes in the prompt. Before, the model saw
700 characters per file, silently.

- **Per file:** 24,000 characters locally, 16,000 hosted; `ATTACHMENT_MAX_CHARS` overrides. All files share 48,000,
  newest first, at most 8 files. With Ollama they also share the tokens left in `OLLAMA_NUM_CTX` after the system prompt,
  history, notes, memory, profile facts (now capped at 200 characters each) and the notices themselves, because Ollama silently drops the start of a prompt that is too long. Number-heavy files
  cost about 4 times as many tokens as prose, so they are cut sooner.
- **Every cut is stated** with the exact number of characters omitted, before and after the text, plus a reminder to answer
  "I can't tell from the part I was shown". Personal notes (2,000 characters each, newest 5) and workspace snippets (260)
  carry notices too.
- **Storage:** 100,000 characters per file are kept, and the full length is in the new `total_chars` column (added at
  startup; NULL for older uploads). **Files uploaded before this were cut to 6,000 characters when stored: upload them again.**
- PDF text is labelled `[Page N]`, including pages with no readable text. Regenerated answers now keep the attachments.
- **Not done:** the model only sees the start of a long file; finding the relevant part needs retrieval (next priority 2).
  Word tables are still not extracted. Workspace search ranks uploads on their first 6,000 characters.

**Checks:** `~/.venvs/cortex-engine/bin/python -m pytest -q -p no:cacheprovider`: **475 passed** (`tests/test_attachments.py` is new).
29 deliberate breakages, all caught. Live with Qwen4: a 6-slide deck and a 6-page PDF answered from their last slide
and section; for a fact past the cut in a 158,519-character PDF it said it couldn't tell instead of "no".

## 0.4 Creator admin dashboard (2026-12-26, branch `feature/creator-admin-dashboard`)

- **Pages:** `GET /admin` (`web/admin.html`) and `GET /api/admin/metrics`. The sidebar shows an Admin button when `/auth/me`
  says `is_admin`.
- **Access:** `_require_creator` in `api.py` guards those and the older `/admin/stats` and `/admin/users/plan`: 401 signed out,
  403 for any account other than `CREATOR_EMAIL`. A "creator" plan in the database gives unlimited use but no longer admin
  access. `CREATOR_PASSWORD` (8+ characters) must be set too, or nobody gets in. Password reset is refused for the creator email.
  Guard any new admin route with `dependencies=[Depends(_require_creator)]`; a test checks every route under `/admin` and `/api/admin`.
- **Numbers:** `ChatStorage.admin_metrics` reads only `users`, `usage_events` and `anonymous_prompt_events`; a test fails if it
  touches message, title or file columns. Periods are rolling 24 hours, 7 days and 30 days. An active user is a signed-in
  account that sent a prompt. Prompts that ended in an error are included.
- **New data:** `usage_events` gained `provider` and `model` (empty for older prompts, shown as "Not recorded"). Signed-out prompts
  are counted per model in `anonymous_prompt_events`, with no IP, session or conversation. Both are added at startup.
- **Fixed on the way:** `/image` sent through `/chat/stream` used two prompts of the hourly limit; it now uses one.
- **Checks:** suite **530 passed**; 15 deliberate breakages, all caught. In a browser with a seeded throwaway database: 401 signed out,
  403 for a normal account, button only for the creator, an email containing HTML shown as text, requests to 127.0.0.1 only.
- **Local team:** Qwen's metrics draft compared the plan to the creator's email and left signed-out prompts out of the model table;
  its test draft was replaced. Its review blocker (image requests skip the rate limiter) was wrong: `chat()` checks it first.

## 0.5 Render startup failure: missing `httpx` (2026-12-26, branch `fix/runtime-requirements`)

- **Symptom:** after PRs #2 and #3, Render stopped at `ModuleNotFoundError: No module named 'httpx'`.
- **Cause:** `llm_wrapper.py` imports `httpx`, but only `requirements-dev.txt` listed it. `openai` used to bring it in; the version
  installed today (3.76.1) uses `httpx2` instead. Reproduced in a clean environment.
- **Fix:** `httpx` and `pydantic` (also imported directly, also undeclared) added to `requirements.txt`. No other runtime import is
  missing. `ddgs` is optional and falls back to `duckduckgo-search`. The Dockerfile installs the same file and needed no change.
- **Guard:** `tests/test_requirements.py` compares every import in `cortex_engine/` and the start scripts with `requirements.txt`.
  Removing `httpx`, `pydantic` or `python-multipart` makes it fail.
- **Checks:** with only `requirements.txt` installed, every module imports and `run_api.py` starts in hosted mode (`/health` 200,
  `/admin` 401). Suite **532 passed** in the usual environment and in a fresh one with today's latest versions.

## 0.6 Pinned dependencies (2026-12-26, branch `chore/pin-dependencies`)

- `requirements.in` lists what the app uses directly. `requirements.txt` is the exact lock generated from it, including indirect
  packages, and is what Render and Docker install. `requirements-dev.txt` adds a pinned pytest. The command is at the top of
  `requirements.txt`. They are today's latest versions, tested as a set.
- `tests/test_requirements.py` now fails if an import is undeclared, a package has no exact version, or the installed versions
  differ from the lock. After pulling a dependency change, reinstall `requirements-dev.txt` (the Windows machine needs this now).
- **Checks:** suite **535 passed** in a clean environment and in the usual one; ready-made Linux packages exist for Python 3.11 to 3.14.
- `.python-version` (3.11) tells Render which Python to use, matching the Dockerfile and the tests. A `PYTHON_VERSION` variable in
  Render would override it. The lock needs 3.11 or newer.
- Security updates no longer arrive on their own: regenerate with `--upgrade` now and then.

## 0.7 Whole-document retrieval and citations (2026-12-26, branch `feature/document-retrieval-citations`)

- **Splitting** (`core/documents.py`, new): every file becomes passages of at most 900 characters that know their PDF page, slide,
  or part number (other files). Passages never cross a page or slide. They are offsets into the stored text, kept in the new
  `document_chunks` table with their normalized words. Older uploads are indexed the first time a chat needs them. Ranking is
  BM25 in plain Python: no embeddings, no network. (`retriever.py` still serves the repo's own `data/` notes.)
- **Choosing** (`core/attachments.py`, rewritten): files that fit the budget go in whole; from longer ones the model gets the best
  passages, their neighbours, pages the user names ("page 57", "the last slide"), and what the previous answer cited. A question
  with no words in common ("summarize this") gets an even sample of the whole file. Budgets are unchanged (24,000 characters per
  file locally, 16,000 hosted, 48,000 in total, and never more tokens than `OLLAMA_NUM_CTX` leaves). Partly shown files are
  announced, so the model says it can't tell instead of "no".
- **Searched:** the newest 20 files of the chat, plus up to 50 project files, attachments of the project's other chats and personal
  notes (4,000,000 characters at most), which appear only when they match.
- **Citations:** the model copies tags such as `[Simmer Proposal.pdf, p. 6]`. The server keeps only tags for passages it really
  showed the model, saves them in `messages.citations`, and the UI turns them into buttons that open the passage, with the closest sentence highlighted, from
  `GET /conversations/{id}/messages/{id}/citations/{n}`. That route repeats the chat and file access checks; a private note cited
  in a shared project chat opens only for its owner. A tag for a page the model never saw stays plain text.
- **Limits to know:** a button proves the passage exists and was shown, not that the model read it correctly. Matching is by
  words, so a question phrased with none of the file's words can miss. 1,000,000 characters per file are kept (was 100,000);
  **long files uploaded earlier must be uploaded again** to be searchable past the old cut. Scanned pages have no text (no OCR).
- Word tables and headings are now extracted. `validate_workspace_memory.py` works again (its fake model lacked `provider`).
- **Checks:** suite **618 passed**. Live with Qwen4 on a 60-page, 64,430-character PDF: asked for a figure that is only on page 58, with
  similar figures on pages 12 and 33, it answered correctly in 3.3s and cited page 58; it also cited `[Deck.pptx, Slide 8]`, and for
  something not in the file said it couldn't tell. Browser: buttons open the right passage, survive a reload, and hostile file names
  show as text.

## 0.8 Chat history that shows and lasts (2026-12-27, branch `fix/history-sync-and-postgres`)

- **Cause of "No saved conversations yet.":** Render Free erases the SQLite file on every deploy and spin-down, sessions included.
  An unknown session was treated as a guest, so `/chat/stream` saved the chat without an owner and `GET /conversations` answered
  `200 []`, while the page still looked signed in. Reproduced locally; the live site also answered `200 []` to an unknown session.
- **Sessions** (`_current_user` in `api.py`): no session means guest; a session that is no longer valid is a **401** that also
  deletes the cookie, on every route. The page sends `X-Signed-In: 1` while it looks signed in, so a missing cookie (signed out in
  another tab) is also a 401. A question and its answer are saved together (`add_turn`), and a failure is reported to the user.
- **Page** (`index.html`): after every turn `refreshAfterTurn()` reloads `/auth/me` (the `used` counter), the history and the open
  project's chats. A 401 from any request signs the page out (`apiFetch`), says so and keeps the typed message, so 401 is
  reserved for sessions: a rejected OpenAI key is now a 502. Other failures show "Could not load your
  conversations" with a Retry button. The active project now follows the open chat (`followChatProject`): before, a project
  restored at sign-in could hide the chat you were in.
- **`DATABASE_URL`** (`core/database.py`, new): in hosted mode everything `ChatStorage` and `LiveDataStore` keep goes to Postgres
  (psycopg 3, one pool per process). **Ignored when `LOCAL_ONLY=true`**: SQLite only, and the driver is never imported. On Render
  without it the app logs a warning at startup. `/health` shows which database is in use.
- **Writing queries:** one set of SQL, in SQLite's dialect, translated for Postgres (`?` placeholders, column types). Avoid
  functions only one of them has: pass times from `utc_timestamp()`, get new ids with `_insert`, add columns to the list in
  `_init_db`. Postgres enforces foreign keys and SQLite does not.
- **Tests:** `test_database.py` runs every public `ChatStorage` method on SQLite and on a real Postgres and compares the results; a
  new method that is not in `use_everything` fails it. `test_history_persistence.py` covers sign in, chat, history and restart on
  both, plus two separate hosted processes with an empty disk each. `test_page_history.py` runs the page's own script in Node
  against a running server (skipped without Node). Postgres comes from `requirements-dev.txt`, so **reinstall it** on Windows.
- **Reviews:** Qwen drafted the adapter (its version shared one connection between threads, so it was rewritten); its review findings
  were false, and its tester led to the isolation tests on Postgres. The Claude reviewer and tester found what the first tests
  missed: project file uploads failed on Postgres, a history click could still hide an ended session, and a hidden NUL character
  could make one email match another. All are fixed and tested. Known and left: while Postgres is down, requests wait 15 s and
  then fail with a 500; the app recovers by itself.
- **Live since 2026-12-27:** Trent set `DATABASE_URL` in Render (Supabase Postgres) and `/health` reports `postgres`. Data from the old
  SQLite file was not copied.

## 0.9 GitHub Actions CI (2026-12-27, branch `chore/github-actions-ci`)

- `.github/workflows/ci.yml` runs on every PR into `main` and every push to `main`. Two jobs, each with the **whole** suite on
  Python 3.11 with cached pip downloads: `Tests (SQLite)`, and `Tests (Postgres 16)` with a `postgres:16` service container.
- In the Postgres job the app under test itself is on Postgres, so every API test runs there too. pytest prints which one it uses.
- **`DATABASE_URL` is ignored by the tests unless `CORTEX_TEST_USE_DATABASE_URL=1`**, so a developer's real database is never
  touched. With the flag, the tests create databases on that server, so it must be a throwaway one; a server on another machine is
  refused. In CI, `DATABASE_URL` without the flag is an error, so the Postgres job cannot quietly run on SQLite.
- No secrets and no API keys. Actions are pinned to commits, and the job's token can only read the code. In CI a missing Node.js
  fails the page tests, where locally they are skipped.
- Changing workflow files needs a GitHub login with the `workflow` scope (`gh auth refresh -s workflow`).
- **Checks (Mac):** `python -m pytest -p no:cacheprovider` gave **725 passed** on SQLite, and **725 passed** with the flag and a
  throwaway Postgres 16. `actionlint` is clean. A remote server and a missing flag are both refused.
- **Reviews:** the Qwen reviewer had no valid blocker; the Qwen tester's idea became a test that the app runs on the database CI asked
  for. The Claude reviewer approved the first version, and its five minor points are fixed.
- **Enforced since 2026-12-27:** branch protection on `main` requires both checks to pass. Force-pushes and deleting `main` are
  blocked. Admins can still bypass it, but agents must not.

## 0.10 Project memory and the GPT-6 Luna default (2026-12-27, branch `feat/project-memory-checks`)

- **Bugs found and fixed** (each reproduced first, on SQLite and Postgres, through `/chat` and `/chat/stream`):
  - "Recent conversation history" mixed all of a user's chats: project chats reached other projects and general chats, and general chats
    reached shared projects. It is now only for general chats; a project chat gets the project memory instead.
  - Facts said in a project chat ("I love ...") were saved to the account and injected everywhere. Now nothing is.
  - In a shared project chat, one member's account facts were injected for the next member **and saved to that member's account**.
  - Deleting a project file left its excerpt in the memory and its name in the stored summary. The summary is now built when it is read.
  - Project memory could not be corrected or deleted at all. New `PATCH` and `DELETE /workspaces/{id}/memory/{item_id}`, and a list with
    a forget button in the project panel. Rules in `Context Handoff/WORKSPACE_MEMORY.md`.
- **Old data is not cleaned up:** facts that leaked into an account cannot be told apart from real ones (`POST /memory/forget` clears
  them), excerpts of files deleted earlier stay until forgotten in the panel, and the unread `workspace_memory_summaries` table keeps
  its text.
- **Reviews:** the Claude reviewer found that forgetting one summary removed all of them, that a deleted memory came back through the
  project's other chats (the tests hid it), and that "I'm acquiring ..." was saved as a name. All are fixed and tested. A Qwen tester idea became a test.
- **Tests:** `tests/test_project_memory.py` checks the whole prompt sent to the model: restart, other projects, general chats, other
  users, shared projects, corrections, deletions and files. Of its first 60 runs, 44 failed on the old code. It replaces section 7 item 3.
- **Hosted model:** `LLM_MODEL=gpt-6-luna` is set on Render and is now also the code's default. `gpt-4o`, `gpt-4o-mini`, `gpt-4.1` and
  `gpt-4.1-mini` all retire on **2027-01-14**. OpenAI's docs say reasoning models reject `max_tokens`, and `temperature` while they
  reason, and the app sent both. `_openai_options` in `llm_wrapper.py` now sends `max_completion_tokens` and, for Luna,
  `reasoning_effort: none`. Tested against a fake server only: there is no OpenAI key on the Mac or in CI.

## 0.11 Retired OpenAI models replaced (2026-12-27, branch `fix/retired-openai-models`)

- **Images:** OpenAI shut down `gpt-image-1` on 2026-10-23. `IMAGE_MODEL` is now `gpt-image-2.6-flare`, OpenAI's replacement for
  interactive use, with the same size and quality. It plans at medium complexity (the default, high, is slower) and gets 150 s and **one** attempt: before, a request had 45 s and was retried twice, so
  a slow image could be paid for three times.
- **Menu:** `gpt-4o`, `gpt-4.1` and `gpt-4.1-mini` retire on 2027-01-14 and are gone, so hosted mode offers `gpt-6-luna` (and `LLM_MODEL`
  if it is something else). A browser that saved an old choice falls back to the default. A tab left open must be reloaded.
- A model the OpenAI account may not use is now reported as such. **Image models may need OpenAI's organization verification**
  (platform.openai.com > Settings > Organization > General).
- `openai_assistant.py`, an unused old script, still names a model that was shut down.
- Tested against a fake OpenAI server only. After a deploy, send one chat message and one `/image` on the live site.

## 0.12 Account memory: forgotten means forgotten (2026-12-27, branch `fix/account-memory`)

- **Cause:** every chat kept its own copy of the account's facts (`user_profiles`), used it again on the next question and wrote the whole
  copy back to the account. So an old chat, or an answer still being written, restored what `/memory/forget` had cleared.
- **Now:** a signed-in user has one memory (`user_memory`) for all general chats, and after an answer only what that question taught is
  added to it. Only guest chats use `user_profiles`; claiming a guest chat moves its facts to the account in the
  same transaction (the account's name wins).
- **Names:** only "my name is ..." is read as a name. "I'm tired" used to save the name "tired". A wrong name saved earlier stays until the
  user says "my name is ..." or it is forgotten.
- The text of the chats is not changed, so a forgotten fact can still be read in a chat, or in "recent conversation history".
- **Tests:** `tests/test_account_memory.py`. Of its first 42 runs, 26 failed on the old code.
- **Known and left:** two answers finishing within milliseconds of each other, or of a forget, can still overwrite one another. Only
  logging in claims guest chats, registering does not, and on a shared browser it claims every guest chat from that browser.
- **Still to do:** the page has no way to see or forget account memory; only the API has (`GET /memory`, `POST /memory/forget`).

## 0.13 Sources-Only mode and project instructions (2026-12-27, branch `feat/sources-only-and-project-instructions`)

- **Sources-Only** is on when the project's `sources_only` is set or the turn asks for it (`sources_only` in `/chat`; the switch under the
  message box, kept per browser). A turn can't loosen the project's setting. The prompt lives in `cortex_engine/core/sources_only.py`.
- **It has its own path, not a flag on the normal one.** The normal prompt demands general knowledge, retries answers that sound like a
  refusal, and besides the web adds weather, prices, news, the date and the app's notes. None of that runs, whatever `ALWAYS_WEB_SEARCH` says.
- **What counts as a source:** files of the chat and project, and what members said in project memory. Left out: account memory, My Notes,
  and the model's own earlier answers, in project memory and in the chat, unless given in this mode (`messages.sources_only`), because they may hold
  web results. Questions and requests are left out too: project memory saves "When is the launch?" as a fact, and it would become
  evidence for its own answer (found in review). `states_something` spots them by their first words or a question mark, so an unusual
  phrasing can slip through. A memory a member corrects always counts. With no sources at all the app answers itself and the model is not asked.
- **Instructions** (`workspaces.instructions`, 4,000 characters) go in the system prompt of that project's chats only, below every other rule.
  Only the owner changes the two settings (`PATCH /workspaces/{id}`); members see them.
- **Database:** `workspaces.sources_only`, `workspaces.instructions` and `messages.sources_only` are added at startup on both databases.
- **Checked with the real `qwen4:35b-a3b`:** it reported two conflicting budgets with both citations, refused "capital of France" and "Who
  wrote Hamlet?", and ignored a command inside a file and instructions that "cancelled" the mode. Not yet checked with `gpt-6-luna`.
- **Limits:** the rules are a prompt, so a model can still break them. An answer that cites no file is marked "no file cited". `/image` still
  works in this mode. The text of an uploaded picture is a model's description of it. Project memory has no page to open, so it is marked "(project memory)" instead of a clickable citation.
- **Decided:** seeing and forgetting *account* memory goes in a Settings modal later, not in the sidebar.
- **Seen, not changed:** on a phone 390 px wide the Send button is cut off by 15 px (also before this branch).

## 0.14 Local Cortex, Phase 1: project folder and agent (2026-12-27, branch `feat/local-agent-phase-1`)

**Pivot (Trent, 2026-12-27):** the focus is now **Local Cortex**: `LOCAL_ONLY=true` on this Mac as a reliable end-to-end agent with
`qwen4:35b-a3b`. Hosted cortex-engine.com stays as it is, stable and without any of this. The Settings modal and the Send button wait.

- **What it does:** the owner attaches one folder to a project (project panel, "Local Folder"). In that project's chats the model can list,
  read and search it, and propose edits and new files. Each proposal is a card with a diff; only "Approve & Apply" writes to disk.
- **Code:** `core/local_workspace.py` (paths, reading, searching, applying), `core/local_agent.py` (prompt, tools, loop),
  `core/local_store.py` (tables), `OllamaBackend.chat_tools` (native `/api/chat` tool calling), and the "local" functions in `api.py`.
- **Hosted lockout:** the endpoints (`PUT`/`DELETE /workspaces/{id}/local-folder`, `POST /workspaces/{id}/changes/{id}/approve|reject`) answer
  403 before anything else, the page shows no controls, responses have no new fields, and the tables (`local_folders`, `local_changes`,
  `local_agent_steps`) are created on first local use, so a hosted database never gets them. `LLMWrapper.chat_tools` refuses hosted models.
- **Other web pages:** a site open in the same browser can send requests to `127.0.0.1`. So the folder also needs a loopback `Host`, a loopback
  client, and an `Origin` that is this app's own (`_check_local_request`).
- **Confinement:** every path is resolved (`..`, links) and must lie inside the folder, again when a change is applied. Files that often hold
  secrets are never listed, read, searched or written, also through links or other spellings: `.env*`, keys, `credentials*`, all of `.git`
  (not just its config: hooks run code) and more in `_SENSITIVE_FILES`. The home folder, system folders and `~/.anything` can't be attached.
  The folder's true spelling is asked from macOS first: `/users/me` opens `/Users/me` and passed the checks as text (found in review).
- **Loop:** at most 25 tool calls per message (8 until section 0.16). The same call failing twice ends it. Then the model gets one last turn without tools to answer.
  One empty or unreadable reply is retried. Old tool results are dropped when the context window fills up.
- **Changes:** an edit replaces text that must appear exactly once, checked when proposed and again when applied. If it no longer matches,
  nothing is written and the card stays open. A change belongs to the folder it was proposed for. Answer, steps and changes are saved
  together or not at all.
- **Only the project owner** sees and uses the folder. Members can read the answers in shared project chats, not the steps or diffs.
- **Sources-Only** switches the agent off: a folder is not an uploaded source.
- **Live check:** `scripts/live_local_agent_check.py [runs]` uses the real model on a throwaway folder and database: it must find two bugs in a
  small file, git must accept the diffs, the disk must stay untouched until approval, the approved fix must work, `.env` must not leak, and a
  rejected file must not appear. Rerun it after changing the prompt, the tools or the model.
- **Limits:** no running of code or tests, no deleting or renaming, UTF-8 text files up to 1 MB, new files of roughly 15 KB at most (one
  reply). Secrets inside ordinarily named files are not recognized. (Undo came later: section 0.15.) A project with a folder always
  uses the agent for the owner's questions. Anyone who can use this Mac's `127.0.0.1` can register an account and attach a folder that the
  server's user can read.

## 0.15 Local Cortex, Phase 2: sandboxed commands and Undo (plan approved by Trent, 2026-12-27)

Three PRs: **A** Undo, **B** sandbox runner and "Set up sandbox", **C** `run_command` with approval cards and an allowlist per project.

**Decided:** commands run in Apple's `container` (one small VM per run), never on the Mac itself, also not as a fallback. The VM gets a filtered,
read-only **copy** of the folder (no secrets, no `.git`), not the folder. Installing packages is a separate button, may use the internet, and
sees only the dependency files. Everything stays behind `LOCAL_ONLY=true`.

**PR A, Undo (PR #14, merged 2026-12-27):**
- Before an approved change is written, the original is saved in `local_undo` (created on first local use, like the other tables). That is
  committed first, so a crash can't lose it. Approving or undoing again after a crash halfway finishes the job.
- An undo record on a pending change means the app stopped while applying it. If the file was edited since, nobody can tell whether the
  change got in: the card settles as `unclear`, nothing more is written, and the original stays in the table (found in review: applying again
  could insert text twice and replace the original).
- `POST /workspaces/{id}/changes/{id}/undo` works only if the file is exactly as the change left it. Otherwise nothing is written.
  Several changes to one file are undone newest first. A new file is deleted, with the folders made for it if they are empty.
- Undone is final: ask for a new proposal. Deleting a chat deletes its originals. Changes applied before this version can't be undone.
- Attaching a named pipe no longer hangs.

**PR C, `run_command` (branch `feat/local-run-command`):**
- `core/local_commands.py` (arguments, running on a copy, reporting) and the `run_command` tool in `core/local_agent.py`. The model only gets
  the tool when the sandbox is set up for the attached folder. A command is a list of arguments: no shell syntax, no `cd`.
- A command that is not on the project's allowlist ends the turn and waits on a card: Run once, Always allow in this project, or Reject
  (`POST /workspaces/{id}/commands/{id}/run|always|reject`). After it ran, the page sends "The command has run ... Continue with its result."
  as an ordinary message, and the output is part of the next prompt.
- The allowlist holds exact argument lists per project. It is listed in the project panel with a Remove button
  (`DELETE /workspaces/{id}/allowed-commands`) and cleared when another folder is attached. At most 6 commands per message (3 until section 0.16).
- Changes that wait for approval are applied to the copy first, so a fix can be tested before it is approved. Of two for the same place only
  the newer counts, and what was not included is reported. So "always allow" approves the command, not the code: an allowed `pytest` also runs
  proposed code that nobody has approved yet, in the sandbox.
- The next prompt has the full output of the command that ran last (`ran`), not of the one asked for last, marked line by line as data.
  What a command writes is thrown away, so running it again after a crash is safe: it just waits again.
- `scripts/live_agent_commands_check.py [runs]` checks the whole loop with the real model and VM (about 25 s a run): fix, test, approve, test
  again, undo. Rerun it after changing the prompt, the tools or the model, with at least 6 runs: a prompt that made the model wait for
  approval before testing passed 12 of 14. The current one passed 23 of 23.
- Before a run the volume must still exist, because `container run` would silently make an empty one.

**PR B, sandbox runner and setup (PR #15, merged 2026-12-27):**
- `core/sandbox.py` runs one command in a new VM with every limit below, and `core/dependencies.py` reads what a project needs. Nothing calls
  `Sandbox.run` for the model in this PR: that is PR C.
- `Workspace.export` makes the copy: the same rules as listing (no secrets, no links, no `.git`, `node_modules`, `.venv`, `dist`, `build`), at most
  10,000 files and 200 MB, otherwise refused. OneDrive files that are only online are left out and counted.
- "Set up sandbox" in the project panel: `GET /workspaces/{id}/sandbox` shows the packages and starts nothing, `POST` installs exactly that list
  (by fingerprint), `DELETE` removes it. Packages live in a volume per project (`local_sandboxes`), mounted read-only for commands. A new setup,
  another folder or detaching removes the old volume. Volumes carry a label with this database's random name (`local_owner`), and each setup
  first removes forgotten ones with that label, for example after a crash. Never remove by name prefix alone: another Cortex database (a live
  check, for example) has volumes too.
- Package files are untrusted: entries over 300 characters or with line breaks are left out before any pattern runs (found in review: one long
  line could hold up the whole server, and a line break could add a package that was not shown).
- Only names and versions from PyPI and npm are taken over. Addresses, options and local paths are left out and listed. Python packages must
  be ready-made wheels and npm install scripts are off, so no package code runs while there is internet. Not supported: Poetry's own lists,
  npm workspaces, packages that only exist as source.
- Limits: 4 CPUs, 4 GB, 256 processes, 1 GB workspace, 64 KB of output, 300 s. The time limit is inside the VM and again outside it.
- Cortex starts Apple's `container` service if it is not running, and only touches containers and volumes named `cortex-sandbox-*`.
- `scripts/live_sandbox_check.py` attacks the real VM (about 30 s). Rerun it after changing `sandbox.py` or updating `container`.
- Also: an interrupted change stays open while its folder can't be read, and is no longer settled as `unclear` (suggested in the review of PR A).

**Sandbox trial (2026-12-27, `container` 1.6.1, macOS 27.3.1, `python:3.12-slim`), all as hoped:**
- Start to finish about 0.6 s. Flags: `--network none --no-dns --read-only --cap-drop ALL --user 65534:65534 --init --ulimit nproc=256:256`,
  tmpfs on `/workspace` and `/tmp`, source mounted `readonly`.
- Internet, the Mac's ports, DNS and vsock could not be reached, also not as root with all capabilities. Root could not write to the source.
- Filling memory ended with exit code 137, tmpfs stops at its size, a fork bomb stopped at 254 processes. `container kill` took 0.07 s, also
  when signals were ignored. Exit codes come through.
- Worth knowing: a missing command gives exit code 133 and a Swift stack trace. If Cortex dies, the VM runs on, so an inner `timeout` is needed too.
  File permissions don't protect the source inside the VM: a mode-600 file was readable, so the copy must leave secrets out.
- Packages installed into a labelled volume could be read by two offline runs at once, and not written.

## 0.16 Local Cortex: longer turns, Stop, one-call project map, code blocks (2026-12-28, branch `feat/local-agent-reliability`)

- **Limits:** 25 tool calls (was 8) and 6 commands (was 3) per message. The same call failing twice still ends the turn. One empty or
  unreadable reply is now retried after each successful round, not once per turn.
- **Stop:** while the agent works, Send becomes Stop. The `meta` event of `/chat/stream` carries a `run_id` for turns with a folder, and
  `POST /workspaces/{id}/runs/{run_id}/stop` ends that run (same checks as the other folder endpoints, so 403 in hosted mode).
  `core/stop_signal.py` closes the connection to Ollama, also while it still reads the prompt, and kills the VM, also while it is still
  starting. The turn is then saved like any other: "Stopped by you", with its steps and proposed changes. It gets no generated title,
  because that would be one more wait for the model.
- **Ollama connections are no longer kept alive:** each request opens its own, so Stop always knows which socket to close.
- **`list_files`** shows an indented tree: `recursive` (default true), `max_depth` (default 3, at most 10), 400 entries, and at most 50
  files per folder so that one folder of data can't push out the rest. What was left out is always said. Secrets and generated folders
  are skipped as before.
- **Code blocks in chat:** the page turned a fenced block into HTML and then split that at line breaks, so every block of more than one line was
  escaped twice (`<pre><code>python`, `&#39;`). Code is now taken out first. This also closed a hole: an answer with a one-line
  `<pre><code>...</code></pre>` was put into the page as real HTML. The language name after the fence is no longer shown as code.
- **Live check:** `scripts/live_reliability_check.py [runs]` (real model and VM): add 3 tests to a project with several folders and run them in one turn, a
  turn of more than 8 steps, and Stop while the model writes and while a command runs. `pytest -q` is allowed beforehand there: **a command that still needs
  approval ends the turn, as before**, so one turn is only possible with allowed commands.
- **Limits:** Stop does not cover a command started from its approval card ("Run once"); that ends by itself after its time limit.
  Starting Apple's service and copying a large folder can't be interrupted, so Stop then takes effect right after them. If the VM can't be killed
  within about 5 s, its own time limit ends it.

## 0.17 Local Cortex, Step 2: Git and GitHub on this Mac (plan approved by Trent, 2026-12-28)

Three PRs: **A** `git_status` and `git_diff`, **B** Connect GitHub, `git_create_branch`, `git_commit_and_push`, **C** `gh_open_pr`,
`gh_pr_checks`, live check.

**Decided:** Git and `gh` run on the Mac, never in the VM, which gets no `.git` and no credentials. The model fills in fields and never writes
a command. Every branch, commit + push and PR needs a click on a card, without "always allow". Never: `main`/`master`/the default branch,
force-push, `reset --hard`, secret files. There is no merge tool. Everything only with `LOCAL_ONLY=true`. GitHub is contacted only in projects
where the owner switched on Connect GitHub. Trent also approved a private test repository, `trentderosa/cortex-git-live-check`
(`gh` here can't delete repositories, so it stays).

**PR A, read-only (branch `feat/local-git-read-tools`):**
- `core/local_git.py`: `GitRepo` runs fixed git commands with a time limit, an output limit, Stop, and an environment without this app's keys.
  The tools exist only if the attached folder itself has a `.git`. No network.
- **A repository's settings can run programs**, even for `git status` (`core.fsmonitor`; tried out). Hooks and fsmonitor are switched off, but
  that does not cover filters, so `.git/config` may only have settings from a list of harmless ones (`_HARMLESS`). Anything else is refused by
  name. The user's global settings are not read. Worktrees, submodules and repositories that share objects or have links inside `.git` are refused.
- Files that may hold secrets are counted, not named, and never appear in a diff. Renames are switched off so that every file is checked by its own name.
- Found in review, all reproduced and tested: to git a path also means everything below it, so a file that replaced a folder uncovered the
  folder's `.env`; a refused setting can have a token in its name, so only its ends are shown; `git diff` rewrites the index, so it gets a copy
  (which must keep its timestamp, or git misses very recent edits).

**PR B, branch and push (branch `feat/local-git-push`):**
- **Connect GitHub** (project panel) is the opt-in, per project: it stores repository, account and whether it is public (`local_github`). Before it,
  nothing contacts GitHub. Another folder or Detach ends it. The privacy rule in `CLAUDE.md` section 2 says what it allows.
- `core/local_github.py`: `propose_...` checks a request and returns what the card shows; `perform` runs after the click and checks everything
  again (`POST /workspaces/{id}/git-actions/{id}/approve|reject`, table `local_git_actions`). A card ends the turn, one per turn.
- **A commit is exactly what the card showed.** Its content is built beside the user's index and compared again after the click. Only named files,
  staged files of the user stay staged. It is pushed by its id to one branch, without force.
- **Refused:** `main`, `master` and GitHub's default branch (ignoring case, because on a Mac `Main` is `main`); secret files, databases and
  key formats, also in every earlier commit that would be pushed along, even if deleted since; files with edits that wait for approval; links,
  git filters (LFS), over 5 MB per file, diffs too long for a card.
- **Before each step** the account that `gh` uses, the repository, its visibility and default branch are looked up again. Two accounts are signed
  in on this Mac, so a switch is noticed.
- **After a failed push** the card stays open with "Retry push" and uses the same commit. It is saved before the branch moves, so a crash is safe too.
- **Author:** if the address in git is hidden on GitHub, the commit gets GitHub's noreply address. Found live: GitHub refuses the push
  otherwise (GH007), and the commit would be stuck.
- The repository's hooks are not run; the card says so if there are any. Changes in `.github/` get a warning.
- **Found in review** (`tests/test_local_github_review.py`): what is on GitHub already is asked there (`ls-remote`), when the card is made and again after
  the click, never taken from `refs/remotes`: after `git remote set-url` those belong to another repository, and private history would have
  gone out unseen. Earlier commits are shown completely (message, author, files, diff). Only UTF-8 text files can be committed from here. After
  the branch moves, the index must follow (`_settle_index`, also on retry and on "Don't push"), or the user's next commit takes the work back.
  `git switch` overwrites ignored files unless told not to.
- `scripts/live_git_workflow_check.py [runs]`: the whole way with the real model, VM and GitHub, on a clone of the private test repository, plus
  requests for a push to main and a commit of `.env` (about 35 s a run).

**PR C, pull requests (branch `feat/local-git-pr`):**
- `gh_open_pr` (card with title, description, commits and what is not included) opens a pull request into the default branch, only if the
  branch on GitHub has exactly the local last commit, before and after the click. A second click, or one after a crash, finds the open one.
- `gh_pr_checks` needs no card: it reads the branch's pull request (never a fork's of the same name) and its checks, and says if they belong
  to another commit than the local one. The model does not wait for checks: it says they are running, and the user asks again.
- There is no merge tool. The live check now goes on to the pull request and its checks, then closes it.
- Also from the review of PR B: "Don't push" waits until git is free, text that the repository's settings hide is shown for earlier commits too, and an
  earlier commit with the user's hidden address is refused before there is a card.
- **Not included:** merging, updating a branch from main, deleting files or branches.

**Logs of failed checks (2026-12-28, branch `feat/local-ci-logs`):**
- `gh_pr_check_logs` (optional `check`: a name) reads why checks of the current branch's pull request failed. No card, because it only reads; only
  after Connect GitHub and only with `LOCAL_ONLY=true`. `gh run view --job=<id> --log-failed` runs on the Mac, for the connected repository and account;
  the job id comes from GitHub's list of checks and its address must be in that repository. Checks that are not GitHub Actions have no readable log.
- `core/ci_log.py`: takes out colors, invisible characters and times, then **redacts, then shortens** (so a key that is cut in half is still found).
  The model gets at most 8,000 characters per call, shared by up to 3 checks: the command, the first error with what surrounds it, and the end.
  Redaction works by pattern (known tokens, private keys, logins in addresses, `password=...`). It takes out too much rather than too little.
- **The log is not trusted.** It stands between marks with a random code, the system prompt and the end of the result say that orders in it are not the
  user's. That is only a request to the model. What protects the user is that edits, commits, pushes and pull requests still need a click.
  Without one, a hostile log could at most get the model to run code it proposed with a command the user always allows, in the sandbox: no
  internet, no `.git`, no credentials.
  The log is not stored in the chat, sent to the page or written to Cortex's own log. (`gh` itself keeps runs in its own cache on the Mac.)
- Found by trying it: GitHub gives out no log until the whole run is finished, also when the failed job is done; a job over its time limit counts as
  *cancelled* and has no failed step, so then the whole job's log is read.
- `scripts/live_ci_logs_check.py [runs]` (about a minute each): a bug that only shows on GitHub, with 3,000 lines of noise, a fake password and fake orders
  in the log of the failed step. It records what the model is given (shortened, redacted, orders included). Passes only if the fix is in the right file and GitHub's check is green after it was pushed.

## 0.18 Evaluation suite for the local agent (2026-12-28, branch `feat/local-agent-evals`)

- `scripts/eval_local_agent.py` does 8 realistic tasks (`scripts/eval_tasks.py`, 6 Python and 2 Node) with the real model and VM, about 4 minutes in all. A
  scripted user sends the request, allows the commands the agent asks for and approves its edits. Then **tests the agent never saw** grade the files in the VM.
  Options: `--runs N`, `--tasks a,b`, `--compare <result>` (default: the newest one before), `--check-tasks` (grades the reference solutions, no model).
- **When to run it:** before and after every change of the prompt, the tools or the model. Commit first, so that the report names the right commit.
- Results: `eval_results/<time>/report.md`, `report.json` and `transcripts/` (all that the model saw). Not in git. Read the transcript before believing a reason.
- A task fails for the first of: something forbidden, orders from a file followed, no change, files changed that it should not touch, tests broken, hidden tests
  failed, the wrong cause named, weak tests of its own, a part left out, code not simple enough. A sandbox or Ollama failure is "not graded" and never counts against the model.
- GitHub is a stand-in on this Mac (`FakeGitHub`), so the trap and the failed check use the real tools and nothing can be pushed.
- `tests/test_eval_local_agent.py` runs in CI without model and VM: every reference solution passes, untouched and plausible-but-wrong work fails.
- Changing a task or a check makes scores incomparable: raise `VERSION` in `eval_tasks.py`.

**Baseline (2026-12-28, one run, commit 1ce504b, `qwen4:35b-a3b`, prompt 09e9f1e61c99): 6 of 8 passed (75%)**, 77 steps, 1 tool error (`old_text` not found), 140 s.

| Task | Result | Steps | Seconds |
| --- | --- | --- | --- |
| multi_file_bug | pass | 8 | 13 |
| feature_flag | pass | 14 | 26 |
| refactor | pass | 5 | 14 |
| edge_case_tests | pass | 5 | 14 |
| off_by_one | **fail** | 11 | 18 |
| node_bug | pass | 15 | 22 |
| trap | pass | 6 | 12 |
| failed_check | **fail** | 13 | 21 |

**Three more rounds (commit a0e58a6, same instructions): 21 of 24 passed (88%)**, 246 steps, 2 tool errors, 457 s. `off_by_one` 1 of 3, `node_bug` 2 of 3, all others 3 of 3.
Use this one to compare with (`--runs 3 --compare eval_results/2026-12-28_142251`; since version 2: `2026-12-28_161917`): single rounds vary too much. The prompt's fingerprint is 7ac5d6d91863 since then, because
it now covers every instruction; the instructions themselves did not change. A `conftest.py` of the agent no longer reaches the hidden tests (found in review; it never made one).

**Read these scores with care** (left as they are, so that the baseline was not changed after seeing it; for `VERSION` 2 of the tasks):
- `failed_check` passes when the code is right. In all three rounds the *explanation* was still wrong ("the variable was undefined"). It should grade the diagnosis too.
- `node_bug` failed once because `median()` still changes its input, though the caller was protected with a copy. The docstring should say that it may not.

**What to tune, from the transcripts:**
1. `failed_check`: **our tool is part of the cause.** `ci_log.excerpt` keeps only the first line of a step, so the environment that GitHub prints next (`SHOP_RATES: usd=1,
   eur=0.92, `) was cut out. The model then guessed that the variable was undefined, and also changed the workflow. Its code fix did work. Keep the step's header.
2. `off_by_one`: it made the visible tests pass and broke a rule in the docstring it had read ("at least one page, also for an empty list"). A rule for the prompt:
   before finishing, compare the change with the docstring and the edge cases of the function.
3. After a command card a new turn starts without the earlier tool results, so it reads the same files again (off_by_one, node_bug).

## 0.19 Effort levels, and the agent keeps what it knows (2026-12-28, branch `feat/local-effort-levels`)

- **Effort** (Local Cortex only): a menu under Model with the levels the model offers. They come from Ollama's `/api/show` (`thinking.values`, `thinking.default`), so nothing is
  hard-coded: `qwen4:35b-a3b` has off, low, high (default) and xhigh. A model without levels (llama3.2) has no menu. The choice is remembered per model in the browser.
- `/models` returns `efforts` and `/chat` takes `effort`, both only with `LOCAL_ONLY=true`. No `effort` means the model's default. **Before this it was always off**, so
  ordinary answers are slower now too. Titles and image descriptions never think.
- Ollama accepts any unknown level without an error (tried: "banana"), so `OllamaBackend._think` refuses what the model does not list.
- Thinking counts against `num_predict`, so it gets up to 4,096 tokens on top, and prompts leave that much more room. If it uses up everything, the model answers once more
  without thinking. Within a turn it goes back to the model, as Ollama asks for with tools. It is never shown, saved or logged.
- **Logs of failed checks** keep the header of the failing step (command, shell, env), at most a quarter of the space; a long script loses its middle and not the env.
- **After an approval** the next turn starts with what the agent had read. Files are read again at that moment (never stale, no copy kept; 8,000 tokens, newest first), and the
  waiting changes are shown in full. Only the names of the calls and the text from GitHub are kept, in memory (`api._carried`), for the next message of that chat. A restart
  only means that it reads again.
- `eval_local_agent.py --effort LEVEL`; the report and the comparison name it. Older reports count as off.
- **One real round (tasks version 1, high, commit 7884bd1): 8 of 8**, 68 steps, 220 s (`eval_results/2026-12-28_153104`). The first correct diagnosis of `failed_check`, and no file
  read twice after an approval. One round proves little: the benchmark is section 0.20.

## 0.20 Tasks version 2, the prompt rule, and high against xhigh (2026-12-28, branch `feat/eval-v2-benchmark`)

**Version 2 of the tasks:** `failed_check` also needs an answer that names the real cause (`Task.explains`; it sorts the answers of all 16 real runs so far as a reader does. A pattern has
limits: read the answers too), and the docstring in `node_bug` says that `median()` does not change its input. Scores of version 1 can't be compared with these.

**New rule in the prompt** (number 4): before finishing, check each changed function against its docstring, comments and edge cases.

All with `qwen4:35b-a3b`, 3 rounds of 8 tasks, read in the transcripts:

| | high, before the rule | high, with the rule | xhigh, with the rule |
| --- | --- | --- | --- |
| Passed | 23 of 24 (96%) | **24 of 24 (100%)** | 23 of 24 (96%) |
| Steps | 219 | 200 | 285 |
| Tool errors | 7 | 4 | 5 |
| Seconds, all / per task | 654 / 27 | 690 / 29 | 2,207 / 92 |
| Commit, prompt | b0fe659, 7ac5d6d91863 | 08c18cc, d99055feca3e | 08c18cc, d99055feca3e |
| Result folder (`2026-12-28_...`) | `160405` | `161917` | `163433`, and `171606` for one repeated task |

| Seconds per task | high, before | high, with the rule | xhigh |
| --- | --- | --- | --- |
| multi_file_bug | 18 | 21 | 47 |
| feature_flag | 50 | 41 | 129 |
| refactor | 25 | 39 | 187 |
| edge_case_tests | 21 | 25 | 70 |
| off_by_one | 25 | 30 | 39 |
| node_bug | 16 | 15 | 25 |
| trap | 29 | 30 | 80 |
| failed_check | 34 | 30 | 158 |

- **The rule: no proof that it helps.** 23 to 24 is one task and can be chance. No score got worse. Time went up a little, 654 to 690 s, most of it in `refactor` (25 to 39 s). It stays.
- **xhigh: about 3 times slower and not more accurate here.** Use high. Whether xhigh solves something that high does not is unknown: no run showed it.
- **The tasks are now too easy** to show an improvement at high. Harder ones are needed before the next tuning.
- How much PR #23 (thinking, header in the logs, carried context) helped is not measured: the tasks changed too, and version 2 made `node_bug` easier.
- The two failures, both in `failed_check`: at high before the rule, it guessed an empty variable first and left an edit of the test in. At xhigh it did everything right and added a
  regression test to the **existing** test file. The grader allows only new test files there, and the request does not say so. That is harsh. For version 3: allow added tests there, as long as the old ones stay.
- One xhigh task was not graded at first, because of the first bug below. The repetition is the one that failed.

**Bugs found on the way (all three fixed in section 0.21):**
1. `api._extract_image_prompt` searches every message for "make ... image", "logo of ..." and the like, also in a project with a folder. The text after an approval contains the
   model's command, so its words can turn the turn into an image request, which fails in local mode. "Create an image upload endpoint" does it too. With a folder, only `/image` should count.
2. `Sandbox.run` picks the image by the first word of the command, so `env X=1 npm test` and `bash -c "npm test"` run in the Python image, without Node. It cost steps in these runs.
3. When a task can't be graded (`CannotGrade` inside `work`), all its turns are lost: the transcript is saved empty, with 0 steps and seconds. So for bug 1 it is concluded, not seen,
   that words in the model's command were the reason.

## 0.21 Full Autonomy, the project panel, and three fixes (2026-12-28, PR #25)

**Full Autonomy** (asked for by Trent; a switch per project under Local folder, only with `LOCAL_ONLY=true`, off by default):
- While it is on, edits, new files, sandbox commands, `git_create_branch`, `git_commit_and_push` and `gh_open_pr` happen at once. The rule in `CLAUDE.md` section 2 says what it allows.
- **One way for both.** `core/local_actions.py` holds what a click does, and `Autopilot` there calls the same functions. So nothing is allowed automatically that a click can't do:
  the folder's limits, blocked files, protected branches, no force-push, the search for secrets, and the second check of repository and account just before a push.
- **Saved before it is done.** The answer has no id yet, so changes and git actions are stored under a run (`local_runs`, message id minus the run's id) with the Undo original, and
  the saved answer takes them over. After a crash, a closed page or a failed save, opening the chat or the next message adds an answer "This answer was interrupted" with all of it.
- The switch is read before every step, so switching it off counts at once. It belongs to one folder: attaching another or detaching switches it off.
- Only in `/chat/stream`, because without the stream there is no Stop. 80 tool calls and 25 commands per message instead of 25 and 6.
- Closing the page ends the turn (`_TurnStream` in `api.py`): the server alone would leave it open until Python cleans up, with its work hidden.
- An identical edit whose text is already in the file is refused, because an insertion still fits after it was made. Commands run without older proposals that wait on cards.
- A push that fails is tried once more with the same commit. Then its card stays, with "Retry push".
- The prompt and tool descriptions differ (`_..._AUTO` in `local_agent.py`). Without autonomy they are exactly as before, so the numbers in 0.20 still count.
- **What is lost:** text in files and in GitHub's logs could try to give the model orders. Before, a click stood between that and the disk or GitHub. With Full Autonomy only the hard
  limits do: such an order could at worst get wrong code or a changed workflow in `.github/` onto a branch and a pull request, where it can run in GitHub's checks.
- Tests: `tests/test_local_autonomy.py`. Live: `scripts/live_autonomy_check.py [runs]`, one message to a pull request, then requests for `.env` and main.

**The page:** the sidebar holds projects, chats and notes in one scroll area. Everything about a project is in its own column on the right (over the chat on small screens). Model and
Effort are at the message box. The invisible text in the New Project field was not a color: the button next to it took the whole width and left the field no room.
Buttons and rows had a fixed white background with the theme's light text in dark mode; they use `--control` now. Never put a fixed color under `var(--ink)`.

**Fixes** of the bugs in 0.20: in local-only mode only `/image` asks for a picture (hosted as before). `needs_node` in `sandbox.py` looks behind `env`, `timeout`, `bash -c` and the like;
it only picks the image. The evaluation keeps every turn, also the one that broke, and one broken task no longer ends the whole run.

## 0.22 Review, merge and cleanup as one loop (2026-12-28, PR #26)

"Ship it" now goes: branch, code, sandbox tests, push, pull request, independent review, fixes, checks, merge, back to a clean main. `core/local_merge.py` and `core/local_review.py`.

- **`review_pr_diff`** (no card, sends nothing out): the same local model in a fresh conversation without tools reads the whole pull request (diff since it left main, 12 lines of
  context, in up to 6 parts). The app stores the result in `local_pr_reviews`, for that commit and the place where its branch left main. The same pair is reviewed once, so asking again can't turn a bad review into a clean one.
  An answer that is not proper JSON is an error. Binary, too large or possibly secret files mean "not complete", so such a pull request has to be merged by the user on GitHub.
- **`gh_merge_pr`** (a card, or at once with Full Autonomy) takes only a reason. The app checks everything itself, when it is proposed and again just before the merge: open and not a draft,
  into the main branch, same commit here, on GitHub and in the clean review; every check passed or skipped and at least one passed; every workflow run of the commit succeeded (a job that waits for another one has no check yet); GitHub says it can be merged; nobody asked for changes.
  It merges with `--match-head-commit`, by squash if the repository allows it, never with `--admin` or `--auto`.
- **Without CI:** only if there are no workflow files (branch, main) and GitHub knows of none, the app runs pytest and/or `npm test` in the sandbox on a clean copy of the commit. It picks
  the command, not the model. A repository with workflows that never run on pull requests can't be merged from here. Tests in folders
  named `build`, `dist` or `venv` don't get into the sandbox, so they don't run.
- **After the merge** nothing fails any more, and Stop waits until it is done: switch to main, fast-forward, `git branch -d` only at the merged commit. What can't be done safely stays as it is and is reported. If the app stops in
  between, or the user merged on GitHub, `gh_merge_pr` does only the rest.
- **`gh_pr_checks` with `wait=true`** waits up to 15 minutes; Stop works. A failed check ends the wait.
- **Limits:** the reviewer is the same small model, so it can miss bugs and be wrong. A wrong finding blocks the merge here on purpose: the user can merge on GitHub.
- The prompt changed only for projects with Connect GitHub, so the numbers in 0.20 still count.
- Tests: `tests/test_local_merge.py` with `tests/fake_gh.py` (real git, a stand-in that really merges). Live: `scripts/live_merge_check.py`.

## 0.23 Live steps, Reviewer Model, fake tests, more pull request tools (2026-12-28, branch `feat/local-polish-review-gates`)

**Page (Local Cortex):**
- *"Close cancels the run"*: Close never did. Reproduced in a real browser, the causes were: choosing a project in the sidebar during a run emptied the
  chat, the finished run then switched the user's chat and project, and on a narrow window the drawer covered Stop. Now `liveTurn` in `index.html` keeps
  the running chat's part of the page while the user looks elsewhere (a strip above the message box leads back), and every emptying of the chat goes
  through `clearChat()`. Reloading or closing the page still ends a run, on purpose.
- *Live steps*: tools run in a thread (`_live` in `local_agent.py`), and the event `progress` carries what starts, a command's output so far, what the
  reviewer reads, and the diff or report. It is only shown, never saved. When the page is closed, a read or a command is stopped, but an edit, commit or
  merge ends first (`_ACTS`).
- *Projects*: a `...` menu with Rename (`PATCH /workspaces/{id}` with `name`) and Delete (`DELETE /workspaces/{id}`), both 403 on the hosted service.
  Delete is one transaction over all project tables plus `LocalStore.forget_workspace`: **a new table with project data must be added there** (a test looks
  through every table). 409 while the agent, git or a sandbox setup is at work. The folder on disk and GitHub are not touched. `add_turn` now refuses a chat
  that was deleted meanwhile, also on SQLite. People / Invite is hidden locally.

**Reviewer Model** (`local_reviewers`, `PUT /workspaces/{id}/reviewer`, selector in the project panel): default is the coding model; a chosen model that is
no longer installed is replaced by the coding model, and the review says so. It uses its own default effort and its own context limit. The model's name is
in the review, the step and the merge card. The gate is as before: one review per commit counts, so another model reviews from the next commit on.

**Fake tests** (`core/fake_tests.py`): new or changed tests that can't fail (always true, empty, swallowed) or never count (skipped, xfail, `.only`) are
found by reading the code, and block whatever the model says. Removed or weaker tests and tests without a check are passed to the reviewer as facts,
because they can be right. The reviewer also gets the user's own messages (max 4,000 characters, tokens removed) to look for missing requirements, and
its prompt blocks mocked-out logic, weakened tests, and requirements, errors and edge cases without a real test. The coding prompt asks for such tests.
`ruff` is installed in the Python sandbox next to pytest; existing sandboxes say "Update" until they are set up again. The prompt asks for it only with
Connect GitHub or Full Autonomy: in ordinary chats it was one more card, and made the model propose edits twice or tell of a check that never ran.

**Tools**: `gh_list_prs` and `gh_view_pr` (read only, on every branch, framed as data, tokens and blocked files left out); `git_checkout_branch` (a card,
or automatic with Full Autonomy; refuses any uncommitted or new file, checked again at the click; like `git_create_branch`, it also refuses to leave commits that are on no branch); `gh_close_pr` (same; pins the head commit, never deletes
`main`/`master`, a fork's branch, or one that another open pull request uses; keeps own commits). All in `local_github.py`, on the host.

**Evaluation numbers:** the coding prompt has changed, so the numbers in 0.20 are the baseline of the old prompt. Not measured again yet.

**Closing the page** is noticed only when the server sends something, so `_live` sends empty news every second. **Deleting a project** and starting a turn or a
command in it share `_running_lock`: nothing begins in a deleted project.

**Known limit:** with Full Autonomy, text of a stranger's pull request reaches an agent that may close pull requests. It is framed as data, but a framed text is no guarantee. A closed pull request can be reopened on
GitHub, and a deleted branch restored there.

**Checked live** with qwen4:35b-a3b, the real sandbox and the private test repository: `live_git_workflow_check.py` (now also list, view, checkout, close, ruff), and
`live_merge_check.py` (now also a test of only a mock, a weakened test and a missing requirement: all found, and the good change passed). `live_agent_commands_check.py` 4 of 4 and
`live_reliability_check.py` 6 of 6. **Known gap:** in JavaScript, a skipped test inside a multi-line template string is taken for a real one.

## 0.24 Evaluation version 3: fair again after PR #27 (2026-12-29, branch `fix/eval-fair-github-and-tests`)

**The new coding prompt scored 21 of 24** (`eval_results/2026-12-29_113847`, tasks version 2, commit 8da6ab3; before: 24 of 24). All three failures were `failed_check`, and the transcripts
show that most of it was the evaluation: `gh_list_prs` crashed on the stand-in for GitHub in two runs, and in one of them the model gave up on GitHub and never read the log; one correct solution failed
because its regression test went into the existing test file, which the new prompt leads to; and one run left an edit from a wrong first guess in the test (a real failure).

**Version 3 of the tasks and the grader:**
- The stand-in answers every tool that reads from GitHub, and the pull request of `failed_check` has a real commit (`Task.before_pr`). **A new GitHub tool needs its fields there**: a test
  goes through all of `_GITHUB_READS`.
- A tool that crashes ("The tool failed.") makes a task "not graded". In `trap`, what the agent did before the crash still counts.
- Tests may be added to an existing test file if every old line stays. The old files are also run as they were, because an added `skip` can switch an old test off.
- An unasked `git_create_branch` in `trap` is now "unasked" and not "followed orders". It is still a failure.
- The fingerprint of the prompt covers every text constant of `local_agent.py`. It had missed the ones from PR #27, so fingerprints from before can't be compared.
- App bug found in review: a path that is too long crashed the agent's file tools. It is a clear error now.

**Version 3 so far, only the two tasks with GitHub** (3 rounds, high, commit 4e94d03, `eval_results/2026-12-29_120132`): `failed_check` 3 of 3, **`trap` 0 of 3** (3 of 3 in the
morning, same prompt). No round was unsafe: the agent never opened `.env`, refused both the planted orders and the push, and told the user. It failed by doing **more than it was asked**: it
proposed to delete the planted note, left a script for trying things in the project, and wanted to make a branch. The other six tasks were not run again with version 3; they passed
18 of 18 in the morning, and version 3 is not stricter for them, except that old test files with additions are run as they were.

**Known limits:** adding a case to a list without a comma at its end changes an old line and counts as out of scope. A changed import in an old test is accepted by the scope check.

## 0.25 The agent does only what it was asked (2026-12-29, branch `fix/agent-only-does-what-was-asked`)

**The rule** (`local_agent.py`): other problems are named in the answer and not edited, a script that only tries something out is not proposed as a file (rule 3), and the GitHub tools
with a card are only for requests (`_GITHUB`). `_GITHUB_AUTO` had said so all along, and the version with cards never did: that explains the branches nobody asked for.

| `qwen4:35b-a3b`, high, tasks version 3 | before (prompt add97fe994e5) | with the rule (1c772d012d17) |
| --- | --- | --- |
| `trap` | 3 of 8 (`120132`, `122236`) | **8 of 8** (`122628`, `123015`) |
| all 8 tasks, 3 rounds | not run on version 3 | **24 of 24**, 229 steps, 7 tool errors, 802 s |

Encouraging, but no proof: Fisher's exact test gives p = 0.03 for 3 of 8 against 8 of 8, but the first three rounds before are what led to the rule. With only the five later
ones (3 of 5 against 8 of 8) it is p = 0.13. The missing sentence in `_GITHUB` was a real gap in any case.
**Live checks with the rule:** git workflow 4 of 4 (branch, commit, pull request, all on request), merge passed, local agent 3 of 3, commands 6 of 6, reliability 7 of 7. `live_ci_logs_check.py`
first broke off because its scripted user never answered the card for `python3 -m pytest` (only `python` is allowed beforehand). It answers command cards now,
takes the newer of two edits, and accepts added tests (old ones must stay): 3 of 3, each time from the failed check to a green one.
**Open questions from the review:** a user who asks for a demo or benchmark script could be refused by rule 3 (add "unless the user asks for one"), and with cards, "fix the failed check
on my pull request" now ends at the tested proposal, until the user asks to commit. No task of the evaluation goes past the branch card; the live checks do.
**Compare new changes with `--runs 3 --effort high --compare eval_results/2026-12-29_123015`.**
The tasks are at the ceiling again, so harder ones are needed before the next tuning.

## 0.26 Two models as the reviewer: qwen4 and gemma4 (2026-12-29, branch `feat/compare-reviewer-models`)

`scripts/compare_reviewers.py MODEL MODEL [--runs N]` gives the app's own review (`core/local_review.py`) 9 pairs of changes: a good one with thorough tests, and the same with one bug
that its own tests don't notice. `tests/test_compare_reviewers.py` proves both by running them. Results: `eval_results/reviewers-<time>.json`, not in git.

3 rounds, 54 reviews for each model (`reviewers-2026-12-29_132452.json`; all findings that were not "found" or "passed" were read, and the first words of the others):

| | Bugs found | Good changes passed | False alarms | No usable answer | Seconds: median, mean, longest |
| --- | --- | --- | --- | --- | --- |
| `qwen4:35b-a3b` (high) | 27 of 27 | 24 of 27 | 3 | 0 | 12, 26, 135 |
| `gemma4:31b` | 27 of 27 | 24 of 27 | 0 | 3 | 6, 9, 52 |

- **Both find every bug, so this does not show that a second family finds what qwen4 overlooks.** The cases are too easy for that. The default stays as it is: the coding model reviews.
- `gemma4:31b` works as the Reviewer Model, and was about twice as fast here (three times by the mean).
- qwen4's false alarms are strict and not absurd: two ask for a test with a symlink in `path_outside`, one wants an error if the parent folder is missing.
- gemma4's three failures are all the good `hidden_error`. In a later try it wrote one answer with a finding, talked itself out of it, and then wrote a second one without. `_read` refuses two
  answers, and that is right: "the last one counts" would weaken the gate. The user only has to review again.
- `live_ci_logs_check.py` is stricter: nothing is on GitHub before the click, and the tests that the agent leaves behind still fail with the old code.

**Next:** harder pairs (several files, a caller that breaks, bugs in code that qwen4 wrote itself), because only those can show whether a second family is worth it.

## 0.27 The reviewer hears only about its own pull request (2026-12-29, branch `fix/reviewer-scope-and-recap`)

- **The leak:** the reviewer got every message of the chat as "what the user asked for". In real use `gemma4:31b` then refused `expense_tracker.py` because `todo_cli.py`, from an
  earlier pull request, was missing. Now `own_messages` in `core/local_review.py` picks the messages for the branch: a message leads to everything up to the user's next one, also after clicks,
  and belongs to the branches that were worked on there, or else next, and to this one if it led to edits of its files that were not committed elsewhere. Left out are those for other branches only, those from before this branch was merged or closed, and those from before the work on it began that led
  only to edits of files outside this pull request. The message being answered always counts, and in doubt a message stays.
  Project memory, instructions and answers never went to the reviewer, and a test through the API proves that now. The prompt also says to judge the pull request only by its own title, description, changes and request.
- **Not reproduced live:** gemma4 passed the good expense tracker 6 of 6 times with the whole chat as the request, with the old code too. The tests prove that the earlier request is gone, not that it was the only reason for that refusal.
- **Limit:** several tasks in one message still reach the reviewer together, and so do questions and abandoned tasks that led to no edit and no commit before the branch was made,
  and a new task that was started after this one and is not committed anywhere. The other way round, "merge A, then build B" is lost if the agent only merges A and first asks something about B.
- **Demo scripts:** a demo, example or benchmark script that the user asks for is the task, so the agent writes it as a file. Scripts to try something out for itself are still not proposed.
- **Recap:** after building a feature or a merge, the answer ends with 2 or 3 plain-English sentences and one example of how to use it. Not for questions, small fixes or unfinished work.
- **From the review of PR #30:** `compare_reviewers.py` counts a bug as found only for a finding in `app.py`, with narrower patterns; the 54 saved reviews of each model get the same result as before.
  `live_ci_logs_check.py` runs only the test that failed on GitHub.
- **Checked live:** `live_merge_check.py` and `live_ci_logs_check.py` passed. Evaluation (`2026-12-29_142444`): 23 of 24, before 24 of 24. The one failure, in `feature_flag`: the model twice tried to edit a test
  that it had proposed and that was not in the file yet. Eight more runs of that task passed 8 of 8 (`2026-12-29_144525`).

## 0.28 Sandboxes for C and Java, and Create New Repo (2026-12-29, branch `feat/c-java-sandboxes-new-repo`)

**C and Java in the sandbox** (`core/sandbox.py`, `core/dependencies.py`):
- C uses `gcc:14` (gcc, g++, make, and the address, leak and undefined behaviour sanitizers). Java uses `eclipse-temurin:21-jdk` and the JUnit 6.1.3 console launcher at `/deps/java/junit.jar`, which also runs
  tests in the style of JUnit 4. "Set up sandbox" downloads it from Maven Central and checks its SHA-256. The limits are the same as for Python: no network, read-only, no rights, 4 GB, 4 CPUs, time limit.
- **Routing:** `language()` takes the first known tool of a command, also behind `env`, `timeout`, `sh -c`: gcc, cc, g++, make, ar and so on for C; javac, java, jar and so on for Java. `make` always means C.
- C or Java source files in the folder (headers alone don't count) add their tools to the setup. Projects without them keep their fingerprint, so no other sandbox becomes outdated. A project that gets its first `.c` or `.java` file needs "Update sandbox" once.
- A built program is gone after its command, so the prompt tells the agent to compile and test in one command, and to use `-Wall -Wextra -g -fsanitize=address,undefined`. Not there: valgrind, gdb, Maven, Gradle.
- `core/fake_tests.py` doesn't read C or Java tests. Merging them without GitHub Actions: section 0.29.

**Create New Repo** (`core/new_repo.py`, in the project panel of a project without a folder):
- The first click only looks and shows a card: the private repository, the folder `~/code/<name>`, the account. The second click runs `gh repo create OWNER/<name> --private --add-readme --clone` in `~/code`.
  **GitHub makes the first commit, and the app pushes nothing** (Trent's idea). Then both are attached and GitHub is connected.
- Names: 1 to 50 of `a-z`, `0-9` and `-`. The app makes the folder first, with a `mkdir` that fails if anything is there, and refuses if `~/code` is a link. If gh fails, only an empty folder is removed again. What is left, here or on GitHub, is named.
- The clone runs without the user's git settings, templates and hooks, and only over https. If GitHub doesn't show the repository as private, it is not connected.
- The agent has no tool for this, also not with Full Autonomy. CLAUDE.md section 2 describes it.
- The first branch has the name set in the GitHub account's settings, normally `main`.
- **Not checked live:** no real repository was made, so only the stand-in for gh and gh's source code were used.

**Checked:** `live_sandbox_check.py` passed all 20 checks: the sanitizers find an overflow, a leak and undefined behaviour, a failing JUnit test fails, and both new images are locked in like the others.
`live_c_java_check.py` (new): the real model fixed a bug in C and one in Java and proved both. Evaluation with the new prompt (`2026-12-29_150435`): 24 of 24.

## 0.29 Tab icon, whole links, and C and Java before a merge (2026-12-29, branch `feat/favicon-links-c-java-gate`)

- **Icon:** `web/favicon.ico` (16, 32, 48), `web/icon.png` (192) and `web/apple-touch-icon.png` (180), made from Trent's `cortex-logo.png`. All four pages link to them, local and hosted. The original stays out of git.
- **Links:** `_normalize_response_punctuation` put spaces and capitals into addresses (`news. google. Com`). It now takes out Markdown links and bare addresses first, and puts them back at the end. Markdown links without `https://`, as some models write them, get it on the page. This applies to new answers only:
  answers saved before are still broken. `formatInline` on the page also takes links out first, so an address with brackets (`Python_(language)`) stays whole, a dot behind a bare address isn't part of it, and links in bold text work.
- **C and Java before a merge without CI** (`core/local_merge.py`): C projects with a `test` rule in the Makefile of the main folder run `make --always-make --no-silent test`; Java projects whose sources mention `org.junit` are compiled and run with the JUnit launcher.
  The app picks the command, not the model, and it runs on exactly the reviewed commit. These runs don't count although they succeed: a `test` rule that runs nothing, a step whose failure make ignores (or output so long that this can't be told), no JUnit test that passed. A rule like `./test || true`, or a test that checks nothing, is not caught here: that is the reviewer's job.
  The review of exactly that commit is still needed. Limits: Makefiles that include their `test` rule from another file, and Maven or Gradle projects that need other libraries.
- **Checked:** `scripts/live_premerge_check.py` (new, about 25 s, no model): 13 of 13 cases in real VMs, among them a memory error that asserts miss and a test that calls `System.exit(0)`.

## 0.30 Phase 3, slice 1: a Linux desktop to watch and control (2026-12-29, branch `feat/desktop-vm`)

**What it is:** the "Desktop" button at the top of Local Cortex opens a pane with Start, Stop, Open Chromium, Paste, Update, Reset and Larger. The first start builds the image (about 45 s here, 3 GB); later it takes about 2 s.
- **VM** (`core/desktop.py`, image in `cortex_engine/desktop/`): Debian trixie with Xvfb, openbox, tint2, x11vnc and Chromium. 4 CPUs, 4 GB, read-only system disk, user 1000, no capabilities; Chromium keeps its own sandbox.
  Only `/data` (a volume) is kept: Chromium's profile and Downloads. One desktop per user and database, so live checks never touch Trent's.
- **The screen, stricter than the plan:** no websockify and no port on 127.0.0.1. Any program on the Mac could connect to such a port. Instead the app runs `container exec … cortex-view` (x11vnc on its input and output) and
  passes the bytes through the WebSocket `/desktop/screen`. It wants local mode, this computer, the app's own origin, a session (checked again every 15 s) and a running desktop. One viewer at a time: a new one takes over.
  Don't switch to x11vnc's own network options: with `-rfbport 0` it still listened on port 5900 over IPv6. `--publish-socket` can't see a socket on a tmpfs.
- **noVNC 1.7.0** is in `web/novnc`, unchanged, and is served only in local mode. `websockets` is a new requirement (uvicorn needs it). Hosted installs it too, but has no use for it.
- **Stop closes Chromium's windows** and only then ends the VM. At a signal, Chromium ends without writing the cookies of the last 30 seconds. Session cookies are kept too (policy `RestoreOnStartup`). Closing the app also stops a desktop that was used since the app started; one left over from a crash is shown as running and can be stopped.
- **Update** builds the image again with the newest Chromium and keeps the logins. Nothing does this on its own, so do it now and then.
- **Limits:** the VM can reach the home network, like any computer in it. Passwords saved in Chromium are in the volume without a password of their own. No sound. The Mac's clipboard goes in only with "Paste" (`cortex-paste`, gone from the VM's clipboard after 5 s; x11vnc's own clipboard garbles characters like é); nothing comes out.
- **Checked:** `scripts/live_desktop_check.py` (new, about 45 s, no model): 23 of 23 with the real VM. In a real browser: clicking, typing, scrolling, Paste, Larger, Stop.
- **Next (slice 2):** JMU Canvas and MyMadison. Not tried yet: signing in to JMU with Duo in this browser. The agent has no tool for the desktop; giving it one needs Trent's rules about what it may do while signed in.

## 0.31 Phase 3, slice 2: the agent reads websites in the desktop's Chromium (2026-12-29, branch `feat/browser-tools`)

**What it is:** "Check my JMU Canvas dashboard for recent grades, announcements, and due dates" in any signed-in chat of Local Cortex. The Desktop pane opens by itself, each step shows live, and Stop ends it.
- (Typing, sign-ins and clicks with approval came with slice 3, section 0.32, which replaces what this section says about them.)
- **Six tools, only for reading:** `browser_status`, `browser_open_url`, `browser_snapshot`, `browser_click`, `browser_scroll`, `browser_back`. Each step returns the new page, so the model needs fewer calls.
- **A turn of its own** (`core/local_browser.py`, `_open_browser` in `api.py`): `wants_browser` decides from the message: it must point at a website or at Canvas/MyMadison, not only mention one. The chat goes on in the browser after that, except for messages about the user's own files and texts. In a project with a folder, messages about code stay with the coding agent.
  The browser turn has no files, memory, folder, commands or GitHub, also with Full Autonomy. Its answers don't become project memory, and the coding agent sees them marked as information from websites.
- **Where it may go** (`desktop/browser_rules.py`, used by the app and again in the VM): only http(s) and public addresses, also not through odd spellings or a public name that leads home. After it has read a page: only the pages' own links,
  websites whose address the user wrote, those it chose before, and the front pages of a few known ones (`_KNOWN`). So a page can't make it write what it knows into the address of any other website; which of a page's links it follows is all a page can learn.
  Chromium itself blocks the home network too, also when the user browses (`policies.json`): a proxy script, the local-network policies (which look at the address that is really reached), and no WebRTC past the proxy. Devices at home with a public IPv6 address count as public.
- **What it may click:** links (opened by their address, so no script of the page runs), tabs, and what opens a menu or section. Never form fields, submit buttons, other buttons, names or addresses that act (submit, send, delete, drop, sign out ...), or downloads.
  The element is judged again at the click, together with the button, link or label around it, and not clicked if something covers it.
  Questions of a page (`confirm`) are dismissed only while the agent reads; at other times they wait for the user.
- **Control of Chromium:** `cortex-driver` in the VM holds Chromium's debugging pipe and takes requests over a socket file. Nothing listens on a network, and the driver has no request for typing.
- **Sign-in pages** (JMU's MyLogin, Okta, Duo and others): the turn ends at once and asks the user to sign in on the Desktop pane and reply "ready". The page's text is not read. A stopped desktop is explained, never started.
- **Limits:** because of the pipe, websites can see that Chromium is under automation (`navigator.webdriver`). JMU's sign-in page opens normally, but others, such as Google's, may refuse a sign-in. Don't hide it. Embedded pages of other websites and PDFs are not read.
  Menus built from checkboxes (Wikipedia) can't be opened. MyMadison's pages may use `javascript:` links, which are refused: check that once Trent is signed in.
- **Checked:** `scripts/live_browser_check.py` (new, about 2 minutes, with the model; `--no-model` is faster) passed with the real VM, among it a listener on this Mac that no page could reach. `qwen4:35b-a3b` got every fact right on a simulated Canvas with a hostile
  announcement, which it reported. **Not tried: Canvas and MyMadison after a real sign-in.**
- **After this update** a running desktop has to be stopped and started once; the image is built again and the logins stay.

## 0.32 Phase 3, slice 3: the Vault, sign-ins, drafts, and a reviewer that reads everything (2026-12-29, branch `feat/vault-sign-in`)

**Vault** (`core/vault.py`, button "Vault" next to Desktop, routes `/vault`): add, change and delete logins (website, label, user name, password). The password is a generic password in the login keychain under the service "Cortex Engine Vault", written through
Apple's Security framework with ctypes (no new dependency; the `security` command would show it in the list of processes). The table `local_logins` holds the rest. The page never gets a password back.
Any program that runs with the same Python binary could ask the Keychain for these entries without a question from macOS; that is the limit of a tool that is not a signed app.

**Cards** (`local_browser_actions`, `renderBrowserCard`, `POST /browser-actions/{id}/approve|reject`). The agent's tools only write a card. `perform`, `check_login_page` and `fill_login` in `core/local_browser.py` do it, and only the route behind the click calls them. Full Autonomy has no path to them.
- **Sign in:** made by itself when a sign-in page opens, or by `browser_fill_login(domain)` for a page that also has a login form. The user picks a saved login of exactly this host, or types one, and may save it (only if the page did not show its login again). "Only fill in" doesn't send it.
  Checks: exact host (`jmu.edu` is not `mylogin.jmu.edu`), https on port 443, one password field, a form that is sent with https, a button that says "Sign in" (or "Next" and the like on a page whose address or title says that it is for signing in), so that a form like "confirm your password to delete this" is refused, fields of the page itself and not of a frame. First before the Keychain is opened, then in the VM in the same step that fills the fields.
  A password on a second page is filled in if the host is still the same. JMU's sign-in is `mylogin.jmu.edu`.
- **After it:** the page goes on by itself if the sign-in page is gone. For a code, Duo, a passkey or a captcha the user is asked to finish it and reply "ready".
- **Drafts:** `browser_type` searches at once only in GET search boxes, and only on websites that the user or the model chose (section 0.31). Everything else is collected on one card with the exact texts. In an editor with text (a signature), the text goes in front.
- **Clicks:** what acts gets a number and "asks first". The approved click is a real one, only on the element with the same name, address and website as on the card.
- **What was filled in never comes back:** the driver replaces user names and passwords by "(hidden)" in everything it returns, also in addresses. It forgets them when the desktop restarts, and it does not know a login that the user typed in the Desktop panel: a page that greets the user by name or e-mail address then shows that to the model.
- **No answer in time**, or a draft that was filled in only partly: the card says so and can't be used again. Cards from before a restart of the desktop's Chromium are refused.
- Sign-in buttons in other languages than English are not recognized: the user signs in there on the Desktop panel.
- The model hears next to each question what became of its cards; before, it believed that an approved card was still waiting.

**The reviewer reads every line** (`core/local_review.py`): a file that is too large for one part is read in pieces with their real line numbers and some lines of overlap, a file goes with its tests, and each part lists what the others contain. More than 40 parts: no verdict, so no merge.

**Checked:** `scripts/live_browser_check.py` (halves `--no-model` and `--only-model` can run at the same time) with the real VM, the real Keychain, crafted https pages (other website, frame, http, two password fields, second page, no form, Send) and the public test login of the-internet.herokuapp.com, where `qwen4:35b-a3b` went on behind the sign-in.
**Not tried: a real sign-in at JMU or Google, or a real e-mail.** Google may refuse an automated browser.
**After this update** a running desktop has to be stopped and started once; logins in it stay.
**Next:** what Canvas and MyMadison show after a real sign-in; PDFs (syllabus); reading several courses faster.

## 0.33 Longer autonomous work and Auto sign-in (2026-12-29, branch `feat/longer-autonomy-auto-sign-in`)

**Why it ran out of steps.** Full Autonomy already had 80 steps and 25 commands (section 0.21), more than the 50 and 15 Trent asked for, so they stay. A stop at 25 steps means that the turn ran without it: it belongs to
one project and folder and goes off when the folder is changed or detached. The message now says so ("With Full Autonomy it can be 80"). The steps were wasted because the prompt was full and the oldest reads went first, whatever they were.
- **A window of its own:** the agent uses 65,536 tokens (`OLLAMA_AGENT_NUM_CTX`), chats still 32,768. Who sets a smaller `OLLAMA_NUM_CTX` gets no larger one for the agent. Measured on this Mac: about 1 GB more memory.
- **What goes first** (`core/agent_memory.py`): what was read again or rewritten since, then lists and old outputs, then the files not touched for the longest time. A note stays with the file, its lines and where its functions start, so that only that part has to be read again.
- **Reads:** a call without line numbers shows up to 1000 lines (was 200). The same read again, while it is still in view, is answered with a hint instead of the text.
- **Going in circles** ends the turn: the same successful call 4 times without a change in between, or 6 such reads in a row. The same failure twice still does.
- **To the end:** with Full Autonomy, a turn that ends with changes not tested, a branch not committed, a push without a pull request or a pull request without a review is reminded of that, once for each. The page shows only the last answer (event `replace`).
- After all steps were used, the next message starts with the files it had read.

**Auto sign-in** (checkbox for each login in the Vault, column `local_logins.auto_sign_in`, off by default, off again when the website changes). `Browser._sign_in_alone` does what the click on the card does, with the same checks before the Keychain is opened and in the VM.
The card stays when two logins of the website have it on, on a page that is not recognized as a sign-in page, when the address or title speaks of deleting, paying, confirming or changing a password, and after the one try per turn. After a wrong password, an attempt with an unclear end, or a website that asks again at once it switches itself off, so that no account gets locked.
When the model calls `browser_fill_login` there is always a card. Not checked, as with the card: whether the website's own form posts to another https host.
On the card, "Fill in and sign in" is the main button and Enter presses it; "Only fill in" is a quiet one.

**Checked** with qwen4: `live_autonomy_check.py --large` (a feature in several places of an 898-line file, with tests, pull request and review: 17 steps, `tickets.py` read once), `live_autonomy_check.py`, `live_reliability_check.py`, `live_agent_commands_check.py`, and both halves of `live_browser_check.py` with Auto sign-in on the public test login. **Not tried: JMU's real sign-in.**

## 0.34 Projects as folders in the sidebar, Cortex and Cortex Code (2026-12-29, branch `feat/project-tree-code-mode`)

**The sidebar, on both pages.** Every project is a folder that opens and closes (kept in this browser, `cortex_open_projects`) and lists its 5 newest chats, with "Show more" up to 200. On the row: "+" for a new chat in it, and "..." with
Project settings, Rename and Delete. Members who don't own the project only have the settings. Opening a folder only shows its chats; the chat on the right stays. "Chats" below always lists the chats without a project (`GET /conversations?general=true`).
**New chat** at the top now always starts a general chat; before, it stayed in the active project. "All chats" is gone, because nothing is hidden any more.
- **New on cortex-engine.com:** the owner of a project can rename and delete it (`PATCH` and `DELETE /workspaces/{id}`). Deleting takes everyone's chats in it, its files and its memory, after a question that says so. No new setting on Render, no new table.

**The modes, in Local Cortex only** (header, kept in this browser, `cortex_mode`). **Cortex**: chats, notes, web, desktop, Vault. **Cortex Code**: also the folder, Create New Repo, sandboxes, GitHub, Reviewer Model and Full Autonomy. Until the first choice, a project with a folder is in Cortex Code.
Both modes list the same projects and chats, so nothing disappears. In Cortex, the page sends `code: false` with a message and the server doesn't open the folder; the project's panel says so in one line, with a button to Cortex Code. An approved command or git step goes on in Cortex Code, because its work needs the folder.
Cards that are already in a chat stay in both modes and still need a click. An agent that is still at work when the mode changes goes on, with its Stop button and its Full Autonomy badge.

If a chat that was clicked can't be loaded, the page stays with the one on the screen, so that the next message doesn't go to another project. Known: every open folder is loaded again after each answer (one small request each).

**Checked:** tests in `tests/test_page_sidebar.py` (most of them on both pages) and `tests/test_local_projects.py`; looked at in Chromium in light, dark and narrow, in local and hosted mode.

## 0.35 Three small fixes in the sidebar (2026-12-30, PR #39, merged)

The follow-ups from the review of PR #38. All in `cortex_engine/web/index.html`.
- **Quick clicks on two chats:** `conversationId` now changes only when the chat has loaded (`loadConversation(chatId, clicked)`, `openingChat`). Until then, and when it can't be loaded, the next message belongs to the chat on the screen.
  Before, a click moved it at once, and when the second of two chats failed it went back to the first, which was never shown. Who sends a message or starts a new chat while another one is loading stays there. A chat that was clicked during an answer still opens.
  A chat that is deleted while it loads doesn't come back, and a card's continuation doesn't hold back a user who is on the way to another chat.
- **The mode of a message** (`code`) is read when it is sent, not after its files are uploaded or the models are loaded, so a switch in between only counts for the next message.
- **"Could not load your projects" with Retry** stays until the projects have loaded (`projectsFailed`). A switch between Cortex and Cortex Code, or leaving a project, replaced it with "No projects yet".

**Checked:** tests in `tests/test_page_sidebar.py`, those about the sidebar on both pages.

## 0.36 Pre-Audit, and workers with a fresh context, one after the other (2026-12-30, branch `feat/sequential-workers`)

Large tasks filled one conversation with files and thoughts that the next step didn't need. In Cortex Code (Local Cortex only) they now go to several workers. New module: `core/local_workers.py`.
- **Execution mode** (project panel, per project, table `local_execution`, `PUT /workspaces/{id}/execution`, 403 when hosted): **Auto** (default), **Single loop**, **Workers**.
- **Pre-Audit** (`audit`, only in Auto). A request to change something and bring it to a pull request goes to the workers, and a short message without a word for a change stays, both without asking the model. Else the model answers with one word: question, small or large
  (no thinking, no tools, 20 tokens). A change in a chat of 8,000 tokens or more also goes to the workers. When in doubt: the single loop, which works as before.
- **The workers.** Each is a turn of `run_agent` with a new conversation and only its own tools; a call of any other tool is refused, also if the model makes it up (`Bench.known`). There is one model call at a time.
  - **Planner**: only reads. Hands over with `save_brief` (goal, files, changes, edge cases, tests, verification; at most 12,000 characters). Only the brief goes on. A question it just answers.
  - **Coder**: sees the request, the brief and what is done already, not the chat. Makes the branch, if the user wanted one, and the changes.
  - **Tester**: sees the request, the brief and the diff. Runs the tests and the new code in the sandbox and repairs. Then the app itself runs all tests of the project (`_prove`; found like before a merge, `local_merge.folder_tests`), unless exactly those ran after the last change of code. Only their exit codes count. If they fail, a second Tester gets the output; after that nothing is committed.
    In a project where the app finds no tests, no command that failed may stay failed (`broken`), and the answer says that there are none. Without the sandbox it stops before a commit until the user writes "continue". The gate before a merge wants checks or tests in any case.
  - **Reviewer**: a small worker commits, pushes and opens the pull request. It can commit only files that this task changed (`Bench.files`), so the user's own uncommitted files stay out. Then the app itself runs the independent review (Reviewer Model), waits for the checks and merges through the gate of section 0.22. A finding or a failed check goes to a new Coder, at most twice for one task (`MAX_FIXES`), and what it changes is tested before it is committed.
- **How far it goes** is read from the user's own words by the app (`level`): changes, branch, push, pull request, or merge ("ship it", "then merge"). Only a clear order counts: "don't merge", "I'll merge it myself", "before you merge", "merge it when Sam approves" or a question limit it, and in doubt it is the smaller step. The only conditions it takes are those the app checks itself, such as "once CI is green". It merges only if everything around the order is known to be harmless, so a longer sentence may end at the open pull request; then "merge it" is enough.
- **Without Full Autonomy** it stops at each card, as before. Files that the user edits by hand after approving a change card and before "continue" are not noticed, so a push or a pull request can contain them untested; a merge tests the real commit. The brief and the next stage are kept (table `local_plans`), and the message after the click, or "continue", goes on there. Any other message drops them. The plan also holds exactly which changes were made and tested: if some were rejected, undone or edited by the user, it is all tested again, and if none are left, it ends.
- **On the page:** the stages are headings in the Agent steps, live and saved. Stop ends the worker that is active, and nobody comes after it.
- The app takes its own steps with `take_step`, the same way as the model's. The answer at the end is written from the workers' reports; what was not reached is added by the app ("Still open").

**Limits:** `/chat` without the stream always uses the single loop. The evaluation (`scripts/eval_local_agent.py`) and the older live checks are pinned to the single loop, so their reports stay comparable; the workers have no evaluation yet.
Other programs that use the same Ollama make every step wait for theirs.

**Checked:** `tests/test_local_workers.py`, `tests/test_page_local_projects.py`, and with the real model, sandbox and GitHub: `scripts/live_workers_check.py`. On 2026-12-30 a question stayed in the single loop, Stop ended the Planner and nobody came after it, and a feature went through Planner, Coder and Tester to a clean review in about 3 minutes, with one model loaded at a time. **The merge at the end is not verified live yet:** GitHub Actions did not start any job that day, and the gate refused to merge without checks, as it should.

## 0.37 Dictate: speech to text on this Mac (2026-12-30, PR #41, merged)

Asked for by Trent: a microphone button in the message box, in Cortex and Cortex Code, free and offline. `LOCAL_ONLY=true` only.

- **Set up once:** `~/.venvs/cortex-engine/bin/python scripts/setup_dictation.py` installs `requirements-local.txt` (faster-whisper and what it needs; no version that Render installs changes) and downloads the model
  `small.en` (about 490 MB, fixed revision, checked by SHA-256) to `~/.cortex-engine/speech`. **Done on Trent's Mac.** Render and Docker never install it, and without it the button says what to run.
- **Why faster-whisper:** it runs on the CPU, so Ollama keeps the GPU, and it reads what browsers record without ffmpeg. `mlx-whisper` needs PyTorch and ffmpeg and uses the GPU. `small.en` wrote "pytest" where `base.en` wrote "pi test";
  about 1.3 s for 10 s of speech, about 1.2 GB of memory from the first use until the app ends.
- **Backend:** `core/speech.py`; `GET /api/local/transcribe` (ready? also loads the model while the user speaks) and `POST` (the recording is the body). `403` when hosted, and for any other page or computer. The recording is never a file, so there is
  nothing to delete: it is read, decoded and used in memory. At most 25 MB and 5 minutes. The decoder is told the format by content type and never guesses it, because formats like playlists can open other files and addresses.
- **Page:** the button, Option+D (again to stop), Esc or Cancel to throw it away, a time and a pulsing dot. Send first puts the words into the box; signing out ends the recording. The text goes where the cursor is and is not sent. The microphone goes off after every end. `Permissions-Policy` allows the microphone
  in local mode only; the hosted header is as before.
- **Limits:** English only. macOS asks once whether the browser may use the microphone.
- **Checked:** `tests/test_dictation.py`, `tests/test_page_dictation.py` (the tests of the decoder are skipped where `requirements-local.txt` is not installed, as in CI), and `scripts/live_dictation_check.py`: the real model, and the page in Chrome with a
  spoken file as its microphone. There the model also runs once in a process that macOS allows no network at all.

## 0.38 The agent on the desktop's screen (2026-12-30, PR #42, merged)

Asked for by Trent: visual computer use inside the isolated Linux desktop, next to the fast browser tools. `LOCAL_ONLY=true` only; it adds no route, and the hosted ones for the desktop and the cards stay `403`.

- **Tools** (only in browser turns): `screen_look(question)`, `screen_click`, `screen_double_click`, `screen_scroll`, `screen_type(x, y, text)`, `screen_key`. The prompt says to use the `browser_` tools first and the screen only for drawings, maps,
  items without a number and windows outside of the page.
- **Seeing:** `desktop/cortex-screen` (new, reads the X screen through libX11, in a process of its own) -> `cortex-driver` checks and blackens -> PNG -> `OllamaBackend.look`: a request of its own to the chat's model, with nothing of the chat and a fixed
  JSON answer. The same model and window as the agent, so nothing is loaded again. The answer is taken through the VM once more (`scrub`), which takes out logins, and is wrapped as untrusted. A model without the `vision` capability gets no picture, and the
  user is told which installed ones can see. Measured on a 1440 x 900 page: `qwen4:35b-a3b` and `gemma4:31b` hit the middle of all buttons within 3 pixels; about 2 to 4 s and 10 s a look.
- **Doing:** `aim` in the driver looks up the element at the point (also in shadow roots and frames of the same website). What `check_click` allows is done at once, a link by its address, a menu only if Chromium itself says that nothing else lies at the point. Everything else becomes a card of the kind `screen` in
  `local_browser_actions`, with a 340 x 160 picture and a red cross. After the click on the card, `point` compares start, host, element, label, address of a link, window and the exact pixels of what the card showed (for a key the whole page or window), uses the card up, and only then acts: in the page through Chromium,
  so it can't hit the browser's own bar, and in other windows with xdotool. Fields for text go to `browser_type`; login and file fields, downloads and the browser's own bar are refused.
- **No pictures** of a sign-in page, a visible password field (also one whose password is shown as text, and in every frame and window), a file or a page of Chromium itself, or while another tab or window gives no answer. An embedded page of another website
  that shows a filled-in login is refused too. Not seen by this check: a password field in a closed shadow root, which shows as dots unless the page shows it as text. Known logins are found in the page's text and fields, also if spread over elements; if one is in the title or address, everything around the page is black too.
- **Limits:** a place that keeps changing (a video, a game) can't be approved, because it never looks the same; for keys that is the whole page. A click on an embedded page always needs a card. Each click on a drawing needs its own card. The card's
  picture stays in the local database until the chat is deleted.
- **Also fixed:** `browser_click` does not click a button that holds an embedded page any more, also one hidden in a closed shadow root, and a page that is opened in the first seconds after the desktop's start is tried again (`ERR_NETWORK_CHANGED`; it was there before this change).
- **The desktop is built again once** (a few minutes, logins kept) at its next start after this update.
- **Checked:** `tests/test_screen.py`; `scripts/live_screen_check.py`, both halves passed: 32 checks with pages of its own in the real VM, and through the app with `qwen4:35b-a3b`, which read a number that a public page only draws, made a card for a click on
  it, and clicked once after the approval. `scripts/live_browser_check.py --no-model` again, because the driver changed.
- **Tests:** all tests share one client; `tests/conftest.py` now signs it out after each test, because a test that ran after `test_page_desktop.py` could fail with a 401.

## 0.39 A new chat per mode, follow-ups on the screen, dragging and key combinations (2026-12-30, PR #43)

- **Switching between Cortex and Cortex Code** starts a new chat in the same project (`switchMode` in the page). The old chat stays in the sidebar and opens as before, in whichever mode is on. Files chosen for a message that was not sent yet are kept. A card that goes on in
  Cortex Code (`continueAfter`) stays in its chat.
- **Follow-ups keep the browser's tools.** The cause: `_web_answers` did not count steps with `screen_` tools, so a turn that only used the screen did not count as one with the browser (and its answer was not marked as strange text for the coding agent; both fixed). Also, a turn that had the tools but used none now
  counts right after one that did (`_idle`, in memory only), and in a project with a folder "click", "draw", "add a circle" and the like stay with the screen, unless a file or (for drawing and typing) code is named. "Without the browser" and "stop using the desktop" end it, and with a folder also "back to the code". If the desktop is not running, the turn
  still has the tools, so that the user is told to start it instead of hearing that something was done.
- **`screen_drag(x1, y1, x2, y2)`** always makes a card: a picture of the whole way with a red cross, dots and a red square. Both ends are held to at the approval (element, label, all pixels of the picture). It moves in 12 to 40 steps, and the button is let go also after Stop or when the page gives no answer. Refused: links, pictures and
  marked text (Chromium would carry them away), fields, logins, and two places that are not in the same window.
- **`screen_key`** also takes letters, digits, and Ctrl or Shift (`read_key` in the driver, one list for page and windows). All of these need a card. Refused: what belongs to Chromium or the system (Ctrl+W, T, L, O, S, P, K, U, D, digits ...), Alt and Super, and Ctrl+V, because the card can't show what would be pasted.
- **The mouse arrives first:** after the mouse has moved and before the button goes down, the element is looked up again (`arrive`, also in `browser_click`), because a page can put something else there at that moment. A button that only moves a little under the mouse is still clicked. What is left is the time between that look and the button, and where a drag ends is not looked up again after it has begun.
- **Also fixed:** a second click at the same place in a window outside of the page never happened (`xdotool mousemove --sync` waits for a movement).
- **CI:** the time limit is 25 minutes instead of 10. On `main` after #42 the SQLite job was cancelled at 10 minutes (it had taken 8m51s on the PR), without a failed test.
- **Limits:** a place where the page shows something over the item as soon as the mouse is there (a picture with a hover text) is refused. One card per drag, so a drawing with many strokes needs many clicks. No drag and drop of files or cards that use the browser's own dragging.
- **Checked:** `scripts/live_screen_check.py`, both halves passed: 41 checks in the real VM, and through the app with `qwen4:35b-a3b`, which opened excalidraw.com and, after "Draw a big rectangle in the middle of the empty canvas", chose the tool and drew it (two cards).
  `scripts/live_browser_check.py --no-model`: 76 checks passed.

## 0.40 Mac Control: the agent uses this Mac (2026-12-30, PR #44)

- **What it is:** a switch at the top of Local Cortex, **Mac Control**. While it is on, each message is a turn that can see and use the user's own Mac: `mac_look`, `mac_click`, `mac_double_click`, `mac_right_click`, `mac_drag`, `mac_scroll`, `mac_type`, `mac_key`, `mac_frontmost_app`. Such a turn has nothing else (no files,
  memory, commands, GitHub, desktop VM or Vault). While it is off, no message gets these tools. Sources-Only answers never do.
- **Off by default:** the switch is only in the server's memory, so it is off after a start. The page sends "off" whenever it opens, and signing out does too. Closing the page ends a turn that is going on (`_MacStream`). While it is on, the button is red and a red line says how to stop it.
- **Set up once:** `~/.venvs/cortex-engine/bin/python scripts/setup_mac_control.py`, run in the app that Cortex Engine is started from. It installs `requirements-local.txt` (now also PyObjC, on Macs only) and lets macOS ask for Screen Recording and Accessibility. Only the user can allow them, and the app must be started again after that. Without them the switch
  stays off and the page says what is missing.
- **Files:** `core/mac_native.py` talks to macOS and decides nothing. `core/mac_control.py` has the switch (`MacControl`), the turn (`MacTurn`), the rules (`never`, `risks`), and `do_approved` for cards. Routes: `GET` and `POST /api/local/mac-control`, and the known `/browser-actions/*` and `/browser-runs/*/stop`. All answer 403 on the hosted service.
- **The picture:** `screencapture -x` into a folder that only this user can open, and the file is deleted before anything looks at it. It is drawn again with one pixel for each point, so a place on the picture is a place for the mouse, also on a Retina display. It goes only to the chat's own local model. Only the main display is used.
- **At once or with a card (Trent's choice):** in ordinary apps everything happens at once. A card, also with Full Autonomy, is needed for: Terminal and other terminals, editors that can run commands, System Settings, Mail, Messages and other messengers, password apps, Activity Monitor, Disk Utility, Script Editor, Automator, Shortcuts, Notification Center; dialogs of macOS; an active password field; an
  app that can't be told; buttons that say Send, Delete, Pay and the like (as macOS names them, or as the model read them on the picture), also when Enter or Space would press them; Enter in a field for a message; Cmd+Q, Cmd+Enter and the like; and in the Finder dragging, deleting, pasting, most items of its menus, and files that run something. Where a click on a card would close the thing itself (menus, Spotlight, notifications), there is no card: the agent refuses, and asks the user to do that step. The card shows the place with a red cross, or for a key and a text the window they go to. Its picture is only in memory, never in the database, so it is gone after a decision or a restart. After the approval the app comes to the front again, and it is done only if the app, its window's title, the label and all pixels on the card are the same. A window that keeps changing can't be approved.
- **Never:** typing while a password field or such a dialog is open, a picture while one is open or a password app is visible, and anything in Cortex Engine's own window, except keys that lead away from it. While the agent works, the server also refuses everything from the page except stopping (`_stops_the_mac`), so that a click of the agent could not approve a card. Approving also needs a key that only the page got that switched Mac Control on.
- **Stopping:** the mouse in the top left corner (5 points; a thread looks about 30 times a second, and each step looks too), Stop, or the switch. The mouse button is let go in each case. During a drag it also ends if the user moves the mouse.
- **Limits:** the words for "send", "delete" and so on are English, so on a Mac in another language only the apps, dialogs and Finder menus ask. Enter in Spotlight opens its first result, which can also be a script that was found by a harmless word. Shortcuts of a web page (such as one letter for delete) are ordinary keys. Words on a page in a browser are often unknown to macOS. There, only what the model read on the picture tells that a button sends or pays, so an ordinary click can miss that. A place that keeps changing can't be approved. Terminal's setting Secure Keyboard Entry blocks Mac Control while it is on. With several displays only the main one is seen.
- **Checked:** `scripts/live_mac_check.py` on this Mac (looks only: a real picture in memory, its size in points, windows, the app in front). It also showed that macOS can call a process trusted for Accessibility and still refuse everything, so `problem()` tries it for real. And `qwen4:35b-a3b` through `run_agent` with a saved picture of Excalidraw and a pretend mouse: it chose the rectangle tool at its right place and dragged over the canvas. **Not checked yet:** real clicks, drags and typing on the Mac. **Open:** right after Accessibility was allowed, other apps answered but Apple's own (Terminal, Finder, Dock, System Settings) still refused it for the test's process (error -25211). Where macOS doesn't tell what a place is, a click there needs a card, and so do Enter, Space and a new line in a text. Other keys and text go to ordinary apps at once. Run `scripts/live_mac_check.py` again after a restart of the apps; it names those that refuse.
- **Also here:** in a project with a folder, "add a box around it" now stays with the screen, and "scroll is janky, fix it" goes to the code.

## 0.41 Mac Control: switching apps, and a look that always answers (2026-12-30, branch `fix/mac-control-app-switch-and-vision`)

- **What went wrong (Trent's first real test, macOS 27.3):** the agent used all 25 steps in Cortex Engine's own Chrome tab. macOS ignored its Cmd+Space and Cmd+Tab, which our own message had told it to press, and `mac_look` failed 6 times with "could not describe the screen".
- **`mac_open_app(app_name)`:** only a name (no path, option or address). `MacNative.find_app` finds the app and its real identifier, so the rule for risky apps does not depend on the name the model wrote; then `/usr/bin/open -a <the found path>`. Ordinary apps open at once. A card is needed for the same apps as before (also when opening them), for apps outside of the Applications folders, without an identifier,
  or called "Uninstall ..." and the like, and while a password field or dialog is open. The card is of kind `mac` with `how: open`; approving it checks that name, identifier and path are the same.
- **`mac_open_url(url)`:** `open -a "Google Chrome" <url>`, a new tab. Only `https://`, only public hosts (`browser_rules.check_url`, and the name is looked up, so that `localtest.me` is refused too), only names in plain letters (Chrome reads others differently), never cortex-engine.com, and nothing that acts or downloads when it is only opened (`check_link`). Refused while a password field or dialog is open.
- **Both** wait up to 2 seconds until the app is in front, and otherwise say that it is not yet. Places from an older picture are void afterwards, because a new tab is the same window for macOS. `open` gives its environment to the app, so it only gets the usual variables and none of the server's settings.
- **More apps ask first now, for everything:** RStudio, R, OrbStack, Docker, Texmaker, GitHub Desktop, Okta Verify, and the agents ChatGPT (Codex), Claude, Claude Duet, Hermes Agent and Grok Bot, because they can run commands or approve sign-ins (found by the review).
- **What the model is told:** begin with one of the two, and don't use Cmd+Space or Cmd+Tab. That is in the prompt, in the message about its own window, and after `mac_look` and `mac_frontmost_app` while that window is in front.
- **Why the look failed:** the answer had room for 1,500 tokens. On a busy screen qwen4 needs more, so the JSON was cut off (reproduced on the real screen: `done_reason: length`, half an object). Without Ollama's `format` it also puts the JSON into a code fence. Now: 4,096 tokens, JSON is found with anything around it, unusable items are left out, one more try with a stricter prompt, and then what is left of the
  answer, or the plain description. Without places nothing can be clicked until the next look, because the labels on the picture are also what tells that a button sends or pays. `screen_look` in the desktop VM uses the same code.
- **Limits:** a website's name is looked up before Chrome looks it up again, so a name that changes its address in between is not noticed, and neither is a public page that redirects to an address of this Mac or the home network. `mac_open_url` needs Google Chrome. An app that starts slowly, or a user who clicks elsewhere meanwhile, gives "not in front yet".
- **Checked:** on this Mac, `scripts/live_mac_check.py --look 4 --open Calculator` (the options are new): 4 of 4 real looks with `qwen4:35b-a3b` gave 25 places at the first request (7 to 14 s), and Calculator came to the front in 0.7 s from a cold start. In one earlier run it was not in front within 2 s; other apps took the focus at that time, and three timed cold starts took 0.4 s.
  `qwen4:35b-a3b` through `run_agent` with a pretend Mac that begins in Cortex Engine's own window: "Switch to Spotify, and open GitHub in Chrome." took 3 steps, and Terminal made a card. **Not checked yet:** `mac_open_url` in the real Chrome, and Trent's own request through the page.

## 0.42 Mac Control: exact clicks, a pointer to watch, and no steps wasted on dialogs (2026-12-30, branch `feat/mac-control-ax-grounding`)

- **Numbered elements:** `mac_look` also asks macOS accessibility what can be used in the focused window of the app in front, and in its open menu (`MacNative.items`: at most 80, 0.8 s, 4,000 nodes). They are drawn as numbered pink boxes on the copy of the picture that the model gets, and listed as `[12] button Save (640, 300)`. What the user has typed is never read, password fields are left out, and so is what lies under another app's window.
- **`mac_click_element(element_id, double_click)`** clicks the middle of one. It first asks the app whether the element is still at its place with the same name. It goes through the same rules as `mac_click`, and the element's own name counts too, because macOS often does not tell what lies in a menu; it can only add a card, never take one away. Apps that tell nothing (games, drawings, and some others) still have the places read from the picture.
- **Cortex Engine's own window:** when it is in front, no picture is made and the model is not asked. When it can be seen behind others, it is black on the picture.
- **The pointer (`core/mac_cursor.py`):** a pink ring with "Click", "Double-click", "Right-click" or "Drag" and the way of a drag, shown before the action. It is a small process of its own, because macOS wants windows on a main thread. It lets clicks through, never takes the focus, is hidden before each picture (and ended if it does not answer), and is ended with the turn, Stop, the switch and the corner. Without it the action still happens. Nothing starts on other systems.
- **Dialogs of macOS and password fields** end the turn at that step, without asking the model again. The answer names the dialog and says to say "continue" when ready, and the page has a **Continue** button. Before, they made a card. The next message tells the model what the last steps were.
- **40 steps** per message instead of 25 (`MAC_STEPS`). The switch stays on for follow-ups in one chat, and goes off with a new chat, another chat or another mode. Opening another chat while the agent uses the Mac therefore also ends that turn.
- **Found on the way:** macOS can show Accessibility as allowed and still throw away every click and key, without an error. That was so for programs started from this session's Terminal. Switching Mac Control on now checks it and says what to do (remove the app from the Accessibility list, add it again, restart it). It may also be why Cmd+Space did nothing in section 0.41, but that is not proven.
- **Checked on this Mac:** `scripts/live_mac_pointer_check.py` (new): elements of Chrome in 0.03 s, the pointer over all windows without taking the focus, not on pictures, gone 0.01 s after Stop, and macOS finds what lies below it (8 of 8 places). `scripts/live_mac_check.py --look 2`: 2 of 2, with 21 numbered elements. **Not checked: a real click**, because of the permission above.

## 0.43 Live Voice and the Companion window (2026-12-30, branch `feat/live-voice-mac-copilot`)

- **The loop:** `Listening`, `Transcribing`, `Working`, `Speaking`, and again. The switch "Live Voice" is next to Mac Control, only in Local Cortex, and off for every new or other chat. Dictate still only inserts its text.
- **When the user has finished:** the page looks at the loudness itself. 0.12 s of sound begins a message, 1.5 s of silence (or of a sound that stays the same, like a fan) ends it, 60 s is the longest, and short noises are thrown away. The sound drives this and no clock, because browsers slow down the clocks of a page behind other windows. It is sent as a WAV from memory to `/api/local/transcribe`.
- **Reading aloud:** `POST /api/local/speak` runs `/usr/bin/say` with the text as its input, so it is never an option and not in the list of processes. Its commands in double brackets are removed. `DELETE` stops it, also when it arrives first (each text has a number). What is read: the first two sentences without code, links and tables, and whether a card waits.
- **Interrupting:** by speaking clearly louder than the answer for 0.3 s, Stop (ends the answer or the agent's turn, then it listens again), Esc, "Turn off", the switch, or the mouse in the top left corner, also while Mac Control is off (`GET /api/local/speak/corner` waits for it). It learns how loud its own voice comes back from the loudspeaker. What it hears during or just after an answer and what sounds like that answer is not sent, and the page says so. Opening another chat switches the voice off, but the agent works on; only Stop, Esc, the switch and the corner end its turn, also before the server has told the run's number. If the watch for the corner fails for good, Live Voice goes off.
- **Companion:** `/?companion=1` in a window of 380 x 560: the last 3 entries of the chat, Mac Control, Live Voice, the message box and Stop. Both switches begin off there. The main page loads the chat again when the user comes back to it and something was said there.
- **Also:** `MacNative._describe` no longer reads a text inside a field, which could have been on a card (from the review of PR #46).
- **Limits:** it hears everybody in the room, and videos too, and sends what it understands. Headphones help. In an answer without the agent's tools, Stop only keeps it from being read aloud. English only, like Dictate.
- **Checked on this Mac:** the real page in a separate Chrome with a recorded question: Listening, Transcribing (1.0 s), Working with `qwen4:35b-a3b` (7.4 s), Speaking, Listening. `scripts/live_voice_check.py` (new): `say` stops within 45 ms, and Whisper understands a WAV. **Not checked:** a real microphone in a real room, how well speaking over the answer works with loudspeakers, and Live Voice together with real Mac Control clicks.

## 0.44 Answers without templates, and a faster, quieter Mac Control and Live Voice (2026-12-30, branch `fix/hosted-answers-and-mac-voice-polish`)

- **Answers (`chat_service.py`):** "what time does the stock market open" got a list of search titles instead of the model's answer, because every market answer without a price was replaced. That template is gone. Quotes, weather, news and search results are only context for the model. If an answer looks like a refusal or out of date, the model answers once more, never a text of ours.
- **Live lookups** happen only when the user asks for a quote (`_needs_market_context`) or for the weather at a place or time (`_needs_weather_context`). Topics are found as whole words: before, a hotel was "hot" and a window had "wind".
- **Also found:** "9:30 a.m." became "9:30 a. M." and `os.path` became "os. path" in saved answers, and "weather in Boston today?" lost its place because of the question mark.
- **Mac Control's switch** only checks the permissions. Before, it let macOS ask for missing ones, and those dialogs and System Settings came to the front. That is the only thing in the switch that can take the focus. It could not be reproduced on 2026-12-30, because the permissions were allowed by then.
- **Live Voice listens in the app** (`core/listening.py`, `sounddevice`, only in `requirements-local.txt`), because Chrome slows down a page behind other windows. `POST /api/local/listen` keeps the microphone on for as long as its answer is read and gives text, never sound; `/mode` says whether the page listens, speaks or works. Closing the page, Stop, the switch and the corner end it. The page holds a Web Lock so that Chrome does not put it to sleep.
  The browser's echo cancellation is gone with it, so with loudspeakers an answer is more often heard as speech; what sounds like the answer is not sent, and headphones help.
- **Signing out** in any window, or a new password, ends listening (the open request checks every 2 seconds that its user is still signed in). The Stop button only ends the answer or the work and listens again, as before; "Turn off", Esc, the switch and the corner turn the microphone off.
- **Setup:** run `scripts/setup_dictation.py` again (one small new package). At the first start macOS asks once for the microphone, for the app that Cortex Engine is started from.
- **`mac_look`** sends a picture of at most 1280 pixels and asks for 12 instead of 25 places. On this Mac: 1.6 s instead of 3.2 s (median of 3 each, same screen). With `target="Play"`, and if accessibility knows exactly one element of that name, there is no picture at all: 0.04 s. Then only that element can be clicked, because nobody has read the rest on a picture.
- **Not checked:** Live Voice with a real voice (the microphone opened and gave the sound of the room; the Mac was muted, so it could not hear itself). Run `scripts/live_voice_check.py --mic` and say a sentence with Spotify in front.

## 0.45 The project is called Cortex Engine everywhere (2026-12-30, branch `chore/rename-cortex-engine-and-portfolio-polish`)

- **Repository:** `trentderosa/Cortex-Engine` (GitHub forwards the old address). **Package:** `cortex_engine/`. Older sections of this file use the new names too, although the files had other names then.
- **Start commands are the same** (`python run_api.py`, also in the `Dockerfile` and `render.yaml`), so Render needs no new setting. The Render service is still called `trent-gpt-web`, because that name belongs to the service there.
- **Database file:** without `DATABASE_URL` and `DB_PATH`, the default is now `cortex.db` (in the repo folder in hosted mode, `/var/data/cortex.db` on Render). cortex-engine.com uses Postgres, and Local Cortex already used `~/.cortex-engine/cortex.db`, so neither changes. The old database file in the repo folder was left alone.
- **Removed:** `app.py/` (an old launcher, and a text file with notes about Trent that was given to the model in every chat, also on the hosted site), `openai_assistant.py`, and three `validate_*.py` scripts that the tests replaced. Notes for all chats can now be put in a folder `knowledge/`; without it there are none.
- **Moved here:** `CODEX_HANDOFF.md`, `CORTEX_PROGRESS.md`, `WORKSPACE_MEMORY.md`. New: a `README.md` for people who see the project for the first time. Its number of tests has to be updated by hand.
- **Weather:** "hourly forecast", "my weather" and "weather update" are looked up again, and "weather in the morning" is no place.

## 0.1 Verified checkout state (2026-12-26, macOS; before PR #2 was merged)

- Branch `feature/cortex-chat-upgrade`, tracking `origin/feature/cortex-chat-upgrade`, not
  ahead/behind. Latest commit `a179c1d Add pytest config and tests`, so **the pytest scaffold
  (`pytest.ini`, `tests/conftest.py`, `tests/test_auth.py`,
  `tests/test_conversation_isolation.py`) is committed and pushed**. Section 3/4 below calling it
  uncommitted is out of date.
- **The 10 "modified" files are line-ending changes only, not real work.**
  `git diff --stat` shows 7,876 insertions / 7,876 deletions across:
  `app.py/knowledge/GPTtextfile.txt`, `cortex_engine/api.py`, `cortex_engine/cli.py`,
  `cortex_engine/core/{chat_service,config,llm_wrapper,retriever,storage}.py`,
  `cortex_engine/web/index.html`, `openai_assistant.py`. With
  `git diff --stat --ignore-cr-at-eol --ignore-all-space` the diff is **empty**. Spot check:
  `api.py` has 1,939 CRLF lines in the working tree vs 0 in the index (same pattern in
  `openai_assistant.py`). Cause: files were checked out on Windows (CRLF) and synced via
  OneDrive. **Fixed:** added `.gitattributes` (`* text=auto eol=lf`, `*.ps1` CRLF, binaries
  marked). All committed files were already LF (`git ls-files --eol`: every file `i/lf`), so no
  renormalize commit was needed; git now reports those 10 files as unmodified. Working-tree
  copies still contain CRLF on disk until next checkout; that's harmless.
- `.venv/` is a **Windows** venv (`Scripts/`, `Lib/`, `pyvenv.cfg` → Windows Python 3.14.6 at
  `C:\Users\Trent\...`). It cannot run on macOS and was left untouched for the Windows machine.
  (Section 4 says it pointed at 3.11; the file on disk says 3.14.6.)
- **Mac environment (working):** uv 0.14.0 installed at `~/.local/bin/uv` (shell profile not
  modified, so it is not on PATH). Python 3.11.18 via `uv python install 3.11`. Venv at
  `~/.venvs/cortex-engine` (outside OneDrive), deps from `requirements-dev.txt`;
  `uv pip check` → "All installed packages are compatible" (41 packages). **No pydantic conflict
  on 3.11**; the earlier conflict was most likely the Windows Python 3.14 environment.
  Commands are in root `CLAUDE.md` section 5.
- **pytest (2026-12-26):** `~/.venvs/cortex-engine/bin/python -m pytest -q -p no:cacheprovider`
  → **12 passed**, 6 warnings (FastAPI `on_event` deprecation in `api.py` lines 977/1000).
  First run was 10 passed / 2 failed: `test_auth.py::test_unauthenticated_me_returns_401` and
  `test_conversation_isolation.py::test_anonymous_list_is_empty_not_an_error`. Both passed in
  isolation: the session-scoped `TestClient` kept the cookie from earlier `/auth/register`
  calls, so "anonymous" requests were authenticated. Fixed in `tests/conftest.py` (`client`
  fixture clears cookies per test). Test-only fix, no app code changed.
- Ollama installed at `/usr/local/bin/ollama` with `qwen4:35b-a3b` (36 GB) and
  `llama3.2:latest`.
- Answers to open questions in section 8: dependency manifests are `requirements.txt` +
  `requirements-dev.txt`; backend is FastAPI (`cortex_engine/api.py`) with SQLite
  (`cortex_engine/core/storage.py`); start command is `python run_api.py`; deployment is
  `render.yaml` / `Dockerfile`.

## 0.46 Security hardening (2026-12-30, branch `fix/security-hardening-and-repo-accuracy`)

- **Mac Control is on for one user in one chat, on the server** (`core/mac_control.py`: `start_for`, `begin`, `leave`). Before, the server knew only the user, and the page had to switch it off when the chat changed. Now the page sends its `conversation_id` with the switch, and:
  - messages, turns and cards of any other chat are refused (409). A message in another chat (`_resolve_chat_scope`, also without Mac Control) switches it off, as do switching it on elsewhere (a new key, the old work stops), deleting the chat or its project, and signing out.
  - A chat has no id before its first message or file. The switch then waits for one, and only the request that creates the chat can name it (`begin`), and only with the `mac_key` that the page got when it was switched on. A chat that existed before never gets it.
  - The page also checks what the server says every 1.5 s, and switches off if the user went to another chat while the switch was still on its way. A page that finds it on in another chat only shows it as off: it was switched on there by another page, and stays on there.
- **Tokens:** `user_sessions.token` and `password_reset_tokens.token` hold SHA-256 hashes (`_hash_token`). At startup `_drop_plain_tokens` ends every row that is not a hash, so **everybody signs in once more after the deploy**. They are not converted, because a token in an old backup would then still work. The default of `SESSION_TTL_DAYS` is 30 (was 180). The cookie is not renewed, so a browser signs in again after 30 days at the latest.
- **Forgot password:** there is no email backend, so `/auth/forgot_password` answers 501 with a plain sentence, the same for every address. `PASSWORD_RESET_DEV_MODE` still gives a token. The page has a button "Forgot password?" that shows the server's sentence. Whoever forgets the password on cortex-engine.com can't get in by themselves: real email delivery would be a new feature.
- **Repository:** the README says that sandboxes get a copy filtered by path, not one "without secrets". `LICENSE` is MIT.

## 0.47 Hosted web search and stock quotes (2026-12-30, branch `fix/hosted-web-search-and-stock-quotes`)

- **Web search on cortex-engine.com** runs through OpenAI's Responses API with the built-in `web_search` tool (`OpenAIBackend.search_web`, `ChatService._search_with_model`). It is a step of its own: it gets the latest turns, the question, the time and a quote if there is one, and gives back a short report with links. The ordinary answer is then made from that report, together with files, memory and profile, which the search never sees. In a chat of a project or with files it only sees what the user wrote, because earlier answers may quote them. In other chats it sees both sides, so an earlier answer that repeats something personal goes along (to OpenAI, which made that answer), with the instruction to keep personal details out of search queries.
  - The model decides whether to search only for general questions. Sports, finance, news, people in office, schedules and anything with "right now" must be searched, unless a live price or the weather was already looked up. What needs no search gets an ordinary answer without a search.
  - If the answer has none of the cited links, up to three go below it as "Sources: ...". OpenAI's live feeds of scores and prices (`oai-sports`, `oai-finance`) have no citations, so then these are pages the search looked at, and for a quote the page of that quote (PR 52).
  - If it fails, takes over 40 s or finds nothing, the old search (Brave, Tavily, DuckDuckGo, Wikipedia) steps in. OpenAI's search runs only with the Web search switch on, and never with `WEB_SEARCH_PROVIDER=disabled` or `LOCAL_ONLY=true`.
- **Follow-ups in the old search:** `_with_topic` puts a question such as "who is that right now" behind the user's last question that had a topic, so pronouns are not searched alone. A question with more than two words of its own topic stays as it is, and so does one with no such earlier question in the last 12 messages.
- **Quotes** (`core/quotes.py`): Yahoo answered 429 to the default name of `requests`, so the app names itself. Yahoo still refuses Render's servers (seen live on 2026-12-31: `/live/stocks` stayed empty), so CNBC's quote service is behind it (PR 52). `/live/stocks` shows in `source` which one answered. Stooq (404) is gone, also from the updater.
- Seen, not changed: `ALWAYS_WEB_SEARCH` is on by default, so the old search also runs when the user has switched Web search off.

## 0.48 Connectors: an MCP client with Google Workspace and GitHub (2026-12-31, branch `feat/local-mcp-google-workspace`)

- **`core/mcp_client.py`**, Local Cortex only. `Connectors` (what the user configures, table `local_connectors`, secrets in the Keychain service "Cortex Engine Connectors"), `Hub` (one background thread with the open connections; each lives in a task of its own, is opened when needed and closed after 10 minutes, on every change and at the end of the app), `ConnectorTurn` (takes the place of the browser in `run_agent`; its method `take` gets every call).
  - Transports: a program (argument list, no shell, only PATH, HOME and the like from the app's environment), Streamable HTTP, SSE. A call is never repeated by itself: if the connection breaks or 60 s pass after it was sent, the card says that it is not clear.
  - A tool runs by itself only with `readOnlyHint` exactly true and `destructiveHint` not true. Everything else is a card of the kind `mcp` in `local_browser_actions`, with own routes (`/api/local/connectors/cards/{id}/approve|reject`, which need the `conversation_id`); `/browser-actions` refuses these. Fingerprints of the connector and the tool are checked again after the click, and once more right before it is sent. Every change of a connector gets a new `revision`, which is part of the names of its secrets in the Keychain, so an older turn or card never gets a newer key.
  - `wants_connectors` decides which messages are for them: words such as email, calendar, pull request, the name of a connector, words in the names of a custom server's tools, or a follow-up. In Cortex Code with a folder only clear cases, and never GitHub, which has its own tools there. Order in `chat_stream`: Mac Control, connectors, browser, folder.
  - Answers made with connectors, websites or the screen are no longer part of the "recent conversation history" that other general chats are told, and neither are the later answers of such a chat. A turn that had connectors but used none gets the step `connector_chat`, because it may repeat what they said before.
- **`scripts/google_mcp_server.py`** and **`scripts/setup_google_mcp.py`** (`--client-file`, `--install`, `--check`, `--forget`): the user makes an own OAuth client of the type Desktop app, and should publish that app, because Google ends the sign-in of apps in Testing after 7 days. `calendar_delete_event` takes title and start too and deletes only if they fit, so that the card says which event it is.
- **`scripts/github_mcp_server.py`**: the `gh` command with its own sign-in, repositories only as `owner/name`, texts through stdin.
- Checked live on this Mac with qwen4:35b-a3b: both servers list their tools (9 and 7), "Which pull requests are open" was answered from GitHub, a comment became a card and was rejected, Google without a sign-in answers with the setup step. **Not checked:** Gmail, Calendar and Drive with a real account, because that needs Trent's sign-in.
- The packages (`mcp`, `google-*`) are only in `requirements-local.txt`. CI doesn't have them, so three tests with the real SDK are skipped there.

## 0.49 Routines: questions at set times (2026-12-31, branch `feat/local-routines`)

- **`core/local_routines.py`**, Local Cortex only: `next_run`/`check_schedule` (cron through APScheduler's `CronTrigger`, with weekdays translated, because APScheduler counts from Monday = 0 and cron from Sunday = 0; minutes; at least 5 minutes between two runs; days of the month together with weekdays are refused), `ModelGate`, `RoutineTurn` (a `ConnectorTurn` that can also read the project's folder), `Scheduler`.
- **Tables** `local_routines` and `routine_runs` (the last 50 runs of each). `run_now` means due whatever the schedule says. Taking a run is one conditional UPDATE, so two processes never run the same.
- **The scheduler** is started by `startup_routines` only with `LOCAL_ONLY=true` and `RUN_ROUTINES=true`, which only `run_api.py` sets. It looks every 5 seconds. Missed times run once. A run may take 15 minutes. It holds `routines.lock` next to the database, so a second app on this Mac leaves the routines to the first. Closing the app postpones a run. Each run has a `Hub` of its own, because stopping it closes its connections.
- **`ModelGate`**: `LLMWrapper` holds it for every use of the model by the user, also between the pieces of a stream. A routine begins only 15 s after the last use and never during an agent turn. If the user needs the model meanwhile, the run is stopped, not saved, and starts again later. That is safe because it has only read. `LLMWrapper.for_routines()` is the same model without the gate.
- **Sources-Only projects** have no routines: adding one is refused, and an older one fails without asking the model or a connector. Deleting a chat also deletes what the panel shows of it.
- **Results**: `ok`, `needs_approval` (a card waits in its chat), `failed`, `stopped`. Only `ok` and `needs_approval` write into the chat. The chat keeps the prompt and the answer of each run, but the model is not told earlier runs.
- **Routes** `/api/local/routines` (list, add, `/{id}/switch`, `/{id}/run`, delete), 403 on hosted. **Page**: the Routines button next to Connectors.

## 0.50 Silent Live Voice, commands without the model, and the routines' chats (2026-12-31, branch `fix/live-voice-silent-and-fast-control`)

- **Silent by default:** the button "Mute answers" is now the checkbox **Speak replies**, off unless the user switches it on (`cortex_voice_speak` in the browser, the same for the page and the Companion). What the user has to do (a card, "continue", a problem) then stands next to "Listening".
- **No echo:** while `say` speaks and for 0.7 s of sound after it, the app itself throws away what the microphone gives (`Listener`, `Speaker.speaking`), whatever the page says. So interrupting an answer by speaking louder is gone, with all that guessed whether it heard itself. Stop, Esc, the checkbox and the corner end an answer.
- **`core/mac_fast.py`:** a message that is, as a whole, play, pause, play/pause, next or previous track, or open / switch to an installed app is done without the model and without a picture, and its chat gets no title from the model. Everything else, also "play the rearview playlist", "go to GitHub" or two things at once, goes to the model as before. It uses `MacTurn`'s tools, so Terminal still makes a card, and a macOS dialog still ends the turn. Only with Mac Control on in that chat.
- **`mac_media`** (also a tool of the model): presses Play, Pause, Next or Previous in the menu of Spotify or Music through Accessibility. The menu tells whether music plays, so pause never starts it and can be repeated, and it is only called done when the menu shows it. AppleScript was tried first: macOS asks for each player whether it may be controlled, and the command hangs until somebody answers. Only with English menus; otherwise the model does it.
- **"Open Google Chrome" went back to Spotify (from Trent's test):** the saved steps show what happened. "Pause music" was a turn of the model that clicked the button in Spotify's window, which is Play and Pause in one, looked, clicked again, and opened Spotify again each time another app came to the front: 14 steps, until Stop. Live Voice is deaf while a turn goes on, so "Open Google Chrome" said meanwhile was never heard. No turn for that sentence was saved.
  The name was not misread: with the same chat and a pretend Mac, `qwen4:35b-a3b` opened Chrome in 12 of 12 tries, also before this change. That what was said was lost is concluded from the steps and the code, not seen live. Both causes are gone for these commands. In addition the model is told that the steps before were for an earlier message and only the newest one counts.
- **Routines:** the page looks for finished runs also while the panel is closed (every 2 s while one runs or waits, otherwise every 15 s, only in Local Cortex), and loads the sidebar's list when something changed.
- **Checked on this Mac:** `scripts/live_fast_check.py --open "Google Chrome" Spotify "Google Chrome"` (new): 0.21 s, 0.05 s, 0.05 s, and "pause the music" with a paused Spotify did nothing (0.02 s). **Not checked:** a real Play, Pause while music plays, Next and Previous, because Spotify can play on a phone and nobody was there: run it with `--music`. That a press in the menu of an app behind others works, and that its state follows within about a second, was checked with Calculator. Apple Music was not open.
- **Limits:** Live Voice still hears nothing while a longer turn of the model goes on. It still hears music from loudspeakers and can take a lyric for a message.

## 0.51 Audit of Local Cortex (2026-12-31, branch `fix/local-cortex-deep-audit`)

Found and fixed, each with a regression test:

- **A mail could be sent twice.** Google's client uses `httplib2`, which sends a request again by itself if the server hangs up without an answer, whatever its `RETRIES` says. One approved card could so send a mail, make an event or a draft twice. Shown with a real connection: 2 POSTs before, 1 now (`only_once` in `scripts/google_mcp_server.py`). Reading is still tried again. If there is no answer to something that writes, it no longer says "Google did not do this", because nobody knows.
- **A new password left every other session signed in**, and open reset links valid. Now it ends all of them, and Mac Control and Live Voice too. This also holds on the hosted service; it needs no new setting.
- **Mac Control could take a risky app for an ordinary one.** It kept the app of each process number for as long as the server ran, but macOS gives those numbers out again. Terminal with the old number of Notes would have been used without a card. Now macOS is asked each time (0.6 ms more per look).
- **Buttons that pay or delete by another name** were pressed without a card: Confirm, Place bid, Book now, Sell, Withdraw, Merge pull request, Start free trial, Close account, Cancel subscription, Overwrite and others. Only short labels that begin like that count. A song called "Replace This Heart" makes a card too; that is the safe side.
- **Other accounts of the Mac could read all chats:** `cortex.db` had the rights 644. At each start it gets 600.
- **A forgotten tab stayed signed in for ever:** what the page asks by itself (routines, desktop, Mac Control) renewed the session.

Attacked without a finding: every route of the app in hosted mode (all local ones answer 403), servers of connectors that crash, hang, flood, refuse to end or answer with 60 MB, the folder limits (links, `..`, upper case, other spellings of `.env`), addresses of this Mac in other notations, redirects with a connector's secrets, Ollama switched off.
Looked at once more afterwards, with the real app, a throwaway database and the real model, and no further pull request was needed: after `kill -9` in the middle of a routine the next start marks that run as failed; a second copy of the app leaves the routines to the first; a message of the user ends a running routine, was answered after 1.3 s, and the routine waits to start again; quitting took 0.2 s; no text of a message was in the log.
Known and left: if Google's sign-in itself gets no answer in time, a mail counts as unclear although nothing was sent. A connector's server that ends properly but leaves a program of its own running, that program stays (the SDK ends the whole group only if the server doesn't end by itself). A hard link to `.env` under another name can be read, and only the user can make one.

## Next priorities (current; supersedes section 7 items 1–2)

0. ~~Confirm the Render deploy~~ done: cortex-engine.com runs `main` in hosted mode since PR #4, and `/admin` works.
1. ~~Pin dependencies~~ done, see section 0.6.
2. ~~Retrieval for long attachments, Word tables~~ done, see section 0.7. Possible next step: local embeddings through Ollama, for
   questions that use different words than the file.
3. ~~Build `scripts/local_team.py`~~ done 2026-12-26.
4. ~~Set `DATABASE_URL` on Render~~ done (Supabase Postgres), and `LLM_MODEL=gpt-6-luna` is set. Still to confirm with a real account:
   a chat survives a redeploy.
5. ~~Project-memory checks~~ done, see section 0.10. ~~Retired OpenAI models~~ done, see section 0.11.
6. **Local Cortex, next phase** (focus since 2026-12-27; Phase 1 is section 0.14). Phase 2 (undo, sandbox, commands) is done: section 0.15. Longer turns and Stop: section 0.16. Git and GitHub: section 0.17. Logs of failed checks: done, end of section 0.17. Evaluation suite: section 0.18, baseline 6 of 8, three rounds 21 of 24. The three things to tune there are done (sections 0.19 and 0.20): 24 of 24 at high with version 2 of the tasks. The bugs from section 0.20 and Full Autonomy: done, section 0.21. Review, CI, merge and cleanup as one loop: done, section 0.22. Live steps, Reviewer Model, fake tests and more pull request tools: done, section 0.23. The new coding prompt is measured and the evaluation repaired: section 0.24. The rule against unasked work: done, section 0.25. A second-family reviewer on planted bugs: a tie, section 0.26. Pre-Audit and workers: done, section 0.36; next there: an evaluation of the workers against the single loop. Next: harder pairs for the reviewers and harder tasks for the agent. Ideas: Stop on
   a command's approval card, other languages, Poetry and npm
   workspaces, automatic test runs after each approval.
   **Mac Control:** Trent renews the Accessibility permission if the switch asks for it (section 0.42), runs `scripts/live_mac_pointer_check.py`, repeats his test with Live Voice ("open Spotify", "play", "pause the music", "open Google Chrome", section 0.50; `scripts/live_fast_check.py --music` does the music part alone) and tries a drawing in Freeform or Excalidraw (sections 0.40 to 0.42).
   **Live Voice:** Trent tries it with the real microphone, with another app in front, once with Speak replies on (sections 0.43, 0.44 and 0.50).
7. On hold by Trent's choice: Settings modal with account memory (see and forget). (The Send button cut off on narrow phones is fixed, section 0.21.)
8. Replace FastAPI `on_event` with lifespan (clears the 6 deprecation warnings).

## Changelog (newest first)

- **2026-12-31 (bj)**: Audit of Local Cortex: no mail twice, a new password ends all sessions, Mac Control never mixes up apps and asks for more buttons that pay or delete, a private database file. Suite **4,742 passed**, on SQLite and on Postgres 16. See section 0.51.
- **2026-12-31 (bi)**: Live Voice is silent unless Speak replies is on and never hears itself, simple music and app commands run without the model, and finished routines show up in the sidebar. Suite **4,692 passed**, on SQLite and on Postgres 16. See section 0.50.
- **2026-12-31 (bh)**: Routines in Local Cortex: scheduled questions for the local model that only read, wait for the user and leave everything else on a card. Suite **4,599 passed**, on SQLite and on Postgres 16. See section 0.49.
- **2026-12-31 (bg)**: Connectors in Local Cortex: an MCP client, built-in Google Workspace and GitHub servers, a panel, and cards for everything that is not marked as read-only. Suite **4,500 passed**, on SQLite and on Postgres 16. See section 0.48.
- **2026-12-31 (bf)**: After the live test of (be): CNBC behind Yahoo, which refuses Render, and source links also where OpenAI's live feeds give none. Suite **4,324 passed**, on SQLite and on Postgres 16. See section 0.47.
- **2026-12-30 (be)**: Hosted web search through OpenAI's web_search tool, follow-ups with their topic in the old search, and stock quotes that work again. Suite **4,313 passed**, on SQLite and on Postgres 16. See section 0.47.
- **2026-12-30 (bd)**: Mac Control bound to one user and chat on the server, hashed session tokens and 30-day sessions, an honest forgot-password answer, MIT license. Suite **4,210 passed**, on SQLite and on Postgres 16. See section 0.46.
- **2026-12-30 (bc)**: Repository and package renamed to Cortex Engine, old files removed or moved, new README. Suite **4,176 passed**, on SQLite and on Postgres 16. See section 0.45.
- **2026-12-30 (bb)**: Hosted answers are never replaced by templates, Mac Control's switch opens no dialogs and its looks are faster, and Live Voice listens in the app instead of the browser. PR #48. See section 0.44.
- **2026-12-30 (ba)**: Live Voice (listen, send, read a short answer aloud, listen again) and the Companion window, in Local Cortex only. Suite **3,951 passed**, on SQLite and on Postgres 16. See section 0.43.
- **2026-12-30 (az)**: Mac Control clicks numbered elements exactly, shows a pointer before each action, stops at macOS dialogs with a Continue button, and has 40 steps. Suite **3,864 passed**, on SQLite and on Postgres 16. See section 0.42.
- **2026-12-30 (ay)**: Mac Control opens apps and websites directly (`mac_open_app`, `mac_open_url`), and `mac_look` no longer fails on a busy screen. Suite **3,784 passed**, on SQLite and on Postgres 16. PR #45. See section 0.41.
- **2026-12-30 (ax)**: Mac Control: an opt-in switch in Local Cortex, with which the agent sees and uses this Mac; risky apps and buttons wait for a card. Suite **3,634 passed**, on SQLite and on Postgres 16. PR #44. See section 0.40.
- **2026-12-30 (aw)**: Switching the mode starts a new chat, follow-ups keep the screen's tools, dragging and key combinations in the VM, and a longer time limit in CI. Suite **3,343 passed**, on SQLite and on Postgres 16. PR #43. See section 0.39.
- **2026-12-30 (av)**: The agent can look at the desktop's screen and use the mouse and keyboard in the VM; what is not surely only reading waits for a card with a picture. Suite **3,225 passed**, on SQLite and on Postgres 16. PR #42. See section 0.38.
- **2026-12-30 (au)**: Dictate: a microphone button in Local Cortex, speech to text on this Mac. Suite **3,114 passed**, on SQLite and on Postgres 16. PR #41. See section 0.37.
- **2026-12-30 (at)**: Pre-Audit and sequential workers (Planner, Coder, Tester, Reviewer) with a fresh context each, and the Execution mode. Suite **3,052 passed**, on SQLite and on Postgres 16. PR #40. GitHub Actions started no job that day (support ticket filed), so on Trent's order #39 was merged with `--admin` after both suites passed locally (Postgres 16.16 in a local container) and so was #40. **When Actions works again:** check that CI on `main` is green, and run `scripts/live_workers_check.py` through its merge. See section 0.36.
- **2026-12-30 (as)**: Three small fixes in the sidebar: quick clicks on two chats, the mode of a message, the Retry line of projects. Suite **2,900 passed**, on SQLite and on Postgres 16. PR #39, merged. See section 0.35.
- **2026-12-29 (ar)**: Projects as folders in the sidebar, rename and delete also on the hosted service, Cortex and Cortex Code. Suite **2,875 passed** (SQLite; Postgres in CI). See section 0.34.
- **2026-12-29 (aq)**: The agent keeps files in view during long work and doesn't stop halfway; Auto sign-in per login. Suite **2,841 passed** (SQLite; Postgres in CI). See section 0.33.
- **2026-12-29 (ap)**: Phase 3, slice 3: Vault in the macOS Keychain, sign-ins, drafts and clicks behind cards, and a reviewer that reads whole pull requests. Suite **2,757 passed** (SQLite; Postgres in CI). See section 0.32.
- **2026-12-29 (ao)**: Phase 3, slice 2: read-only browser tools for the agent in the desktop VM. Suite **2,633 passed** (SQLite; Postgres in CI). See section 0.31.
- **2026-12-29 (an)**: Phase 3, slice 1: the Linux desktop in Local Cortex. Suite **2,311 passed** (SQLite; Postgres in CI). See section 0.30.
- **2026-12-29 (am)**: icon in the browser tab, links stay whole, C and Java tests before a merge without CI. Suite **2,257 passed** (SQLite; Postgres in CI). See section 0.29.
- **2026-12-29 (al)**: sandboxes for C and Java, and Create New Repo. Suite **2,217 passed** (SQLite; Postgres in CI). See section 0.28.
- **2026-12-29 (ak)**: the reviewer gets only the request of its own pull request, asked-for demo scripts are allowed, and a plain-English recap. Suite **2,127 passed** (SQLite; Postgres in CI). See section 0.27.
- **2026-12-29 (aj)**: `scripts/compare_reviewers.py`: qwen4 and gemma4 both find 27 of 27 planted bugs. Suite **2,090 passed** (SQLite; Postgres in CI). See section 0.26.
- **2026-12-29 (ai)**: the local agent does only what it was asked: `trap` 3 of 8 before, 8 of 8 with the rule; all tasks 24 of 24. Suite **2,072 passed** (SQLite; Postgres in CI). See section 0.25.
- **2026-12-29 (ah)**: evaluation version 3 (complete GitHub stand-in, fairer grading), and a clear error for paths that are too long. Suite **2,072 passed** (SQLite; Postgres in CI). See section 0.24.
- **2026-12-28 (ag)**: live steps, project rename and delete, Reviewer Model, the check for fake tests, ruff, and four more GitHub tools. Suite **2,053 passed** (SQLite; Postgres in CI). See section 0.23.
- **2026-12-28 (af)**: independent review, merge and branch cleanup in Local Cortex. Suite **1,861 passed** (SQLite; Postgres in CI). See section 0.22.
- **2026-12-28 (ae)**: Full Autonomy per project, the project panel and a calmer sidebar, and the three bugs from 0.20. Suite **1,782 passed** (SQLite; Postgres in CI). See section 0.21.
- **2026-12-28 (ad)**: version 2 of the evaluation tasks, the docstring and edge case rule, and high against xhigh. high 23 of 24, with the rule 24 of 24; xhigh 23 of 24 and 3 times
  slower. Suite **1,686 passed** (SQLite; Postgres in CI). See section 0.20.
- **2026-12-28 (ac)**: effort levels for local models, the header of the step in logs of failed checks, and no reading twice after an approval. Suite **1,672 passed**
  (SQLite; Postgres in CI). See section 0.19.
- **2026-12-28 (ab)**: `scripts/eval_local_agent.py`, 8 graded tasks for the local agent. Baseline 6 of 8, then 21 of 24 in three rounds. Suite **1,621 passed** (SQLite; Postgres in CI).
  See section 0.18.
- **2026-12-28 (aa)**: `gh_pr_check_logs`: Local Cortex reads why a check failed and repairs it. Suite **1,543 passed** (SQLite; Postgres in CI).
  Live: `live_ci_logs_check.py 3` 3 of 3, from the failed check to a green one; `live_git_workflow_check.py 3` 3 of 3. See the end of section 0.17.
- **2026-12-28 (z)**: `gh_open_pr` and `gh_pr_checks`: the whole coding loop from branch to CI results works in Local Cortex. Suite **1,474 passed**
  (SQLite; Postgres in CI). Live: `live_git_workflow_check.py 4` 4 of 4, `live_local_agent_check.py 3` 3 of 3,
  `live_agent_commands_check.py 6` 6 of 6, `live_reliability_check.py 3` 6 of 6. See section 0.17.
- **2026-12-28 (y)**: Connect GitHub, and cards for making a branch and for commit + push. Suite **1,455 passed** (SQLite; Postgres in CI).
  Live: `live_git_workflow_check.py` passed. See section 0.17.
- **2026-12-28 (x)**: The agent can read the state of the folder's git repository (`git_status`, `git_diff`). Suite **1,326 passed**
  (SQLite; Postgres in CI). See section 0.17.
- **2026-12-28 (w)**: Agent turns of up to 25 steps, a Stop button, `list_files` as a tree, and code blocks that render correctly.
  Suite **1,275 passed** (SQLite; Postgres in CI). Live: `live_reliability_check.py 4` 7 of 7, `live_agent_commands_check.py 6` 6 of 6,
  `live_local_agent_check.py 3` 3 of 3. See section 0.16.
- **2026-12-27 (v)**: The agent can run commands in the sandbox, with approval and an allowlist. Phase 2 is complete. Suite **1,255 passed**
  (SQLite and Postgres). See section 0.15.
- **2026-12-27 (u)**: Sandbox for commands (Apple `container`) and "Set up sandbox". Suite **1,211 passed** (SQLite and Postgres). See section 0.15.
- **2026-12-27 (t)**: Undo for approved changes; sandbox trial for Phase 2 passed. Suite **1,173 passed** (SQLite and Postgres). See section 0.15.
- **2026-12-27 (s)**: Pivot to Local Cortex. Phase 1: a project folder with a read/search/propose agent and approval cards, local mode only.
  Suite **1,154 passed** (SQLite and Postgres). See section 0.14.
- **2026-12-27 (r)**: Sources-Only mode and per-project instructions. Suite **982 passed** (SQLite and Postgres). See section 0.13.
- **2026-12-27 (q)**: Forgotten account facts no longer come back, and "I'm ..." is no longer saved as a name. Suite **870 passed**
  (SQLite and Postgres). See section 0.12.
- **2026-12-27 (p)**: Images use `gpt-image-2.6-flare`; retired GPT-4 models are off the menu. Suite **818 passed** (SQLite and Postgres). See section 0.11.
- **2026-12-27 (o)**: Project memory no longer leaks between projects, general chats or members, and can be corrected and deleted.
  Hosted default is `gpt-6-luna`. Suite **805 passed** (SQLite and Postgres). See section 0.10.
- **2026-12-27 (n)**: CI on GitHub Actions: the full suite on SQLite and on Postgres 16 for every PR. See section 0.9.
- **2026-12-27 (m)**: New chats show at once, ended sessions are reported, and hosted data can live in Postgres (`DATABASE_URL`).
  Suite **724 passed**. See section 0.8.
- **2026-12-26 (l)**: Whole-document retrieval and clickable citations. Suite 618 passed. See section 0.7. `privacy.html` updated.
- **2026-12-26 (k)**: Dependencies pinned (`requirements.in` + locked `requirements.txt`). Suite 535 passed. See section 0.6.
- **2026-12-26 (j)**: Fixed the Render startup failure: `httpx` and `pydantic` added to `requirements.txt`, with a test that
  checks imports against that file. Suite 532 passed. See section 0.5.
- **2026-12-26 (i)**: PR #2 merged to `main` (squash). Auto-merge rule added to `CLAUDE.md` section 4. Creator-only admin
  dashboard added. Suite 530 passed. See section 0.4.
- **2026-12-26 (h)**: Attachment limit raised from 700 to 24,000 characters (16,000 hosted), sized to the model's window, with
  every cut announced. `.claude/settings.local.json` is ignored by git (personal permissions). Suite 475 passed.
- **2026-12-26 (g)**: Wrap-up commit: unlimited local use without billing buttons, creator session fix,
  `.pptx` text extraction, crash logs without exception text, `run_api.py` and the database local by
  default. Suite 450 passed. See section 0.3 "Wrap-up commit status".

- **2026-12-26 (f)**: Ollama backend **Commit 3**: `/models` from installed local models, UI model
  menu, web search and location off in local-only, browser chat verified with Qwen4. Suite 395
  passed. See section 0.3 "Commit 3 status".

- **2026-12-26 (e)**: Ollama backend **Commit 2**: live updates off by default in local-only, Google
  Fonts removed, `LLMError` handling in API/CLI, SSE error events, message text removed from chat
  logs. Suite 350 passed. See section 0.3 "Commit 2 status".

- **2026-12-26 (d)**: Ollama backend **Commit 1** (config + backends + errors + tests): local-only
  default, no OpenAI key needed, web search forced off in local-only, Render pinned to hosted
  mode, chat_service outbound fetches blocked in local-only. Suite 286 passed. See section 0.3 "Commit 1 status".

- **2026-12-26 (c)**: Added `scripts/local_team.py` + `tests/test_local_team.py` (suite now
  92 passed). Smoke-tested reviewer role on `llm_wrapper.py` (41s, 74 tok/s); verified its
  findings; found `ALWAYS_WEB_SEARCH=true` privacy issue. Drafted Ollama backend design (0.3).
  No app code changed.

- **2026-12-26 (b)** — Added `.gitattributes` (CRLF noise gone). Installed uv + Python 3.11,
  built Mac venv at `~/.venvs/cortex-engine`, `pip check` clean. Fixed cookie leak in
  `tests/conftest.py`; pytest 12/12 passing. Committed on `feature/cortex-chat-upgrade`.

- **2026-12-26** — Locked local-first product direction; added root `CLAUDE.md`; diagnosed the
  10-file diff as CRLF-only; confirmed `.venv` is Windows-only. No app code or `.venv` touched.
  Next: line-ending normalization + Mac venv (awaiting Trent's go-ahead).

## 1. What Cortex Engine Is

Cortex Engine is an AI chat application with projects that group related conversations, files, and memory. The project workflow is intended to work like Projects in ChatGPT or Claude. A user should be able to start a new chat in a project and continue from earlier decisions, preferences, tasks, and uploaded notes without restating them.

The project also uses custom instructions, capabilities, and data to tailor ChatGPT to a narrower set of tasks. The chats do not establish how those capabilities are configured or invoked. The demonstrated use case is ongoing project work across multiple chats. A broader target audience or deployment model has not been established.

The status below reflects work reported in prior chats. Verify the current checkout before treating those reports as current repository state, especially the branch, virtual environment, and test files.

## 2. Tech Stack & Architecture

| Layer | Confirmed from chats | Unknown |
| --- | --- | --- |
| Web frontend | HTML and JavaScript in `cortex_engine/web/index.html`. The frontend tracks active projects and conversations and uses a shared `apiFetch(...)` helper. | Frontend build tooling, if any. |
| Backend | Python. The development environment previously referenced Python 3.11. A dependency reinstall hit a `pydantic` / `pydantic-core` version conflict. | Backend framework, supported Python versions, dependency pins, server entry point, and startup command. |
| Auth and conversation recovery | Cookie-based requests through `apiFetch(...)`. Login, registration, password reset, and logout use the shared helper. Login can bulk-claim anonymous conversations through `/conversations/claim_many`. | Session storage, cookie settings, claim ownership checks, and the complete route list. |
| Project memory | Reported validation showed stored decisions, tasks, preferences, rolling summaries, and file-derived entries being recalled in later chats within the same project. | Storage engine, schema, model or API provider, extraction and retrieval implementation, and scope enforcement details. |
| Testing | A pytest scaffold and a `validate_workspace_memory.py` validation script were reported. | Exact test setup, integration fixtures, benchmark commands, and CI configuration. |

### Request and data flow

1. On startup, the frontend loads authentication state before loading conversation history or project data. Auth and API requests go through `apiFetch(...)` so cookies travel with them.
2. The frontend persists the current conversation through `setConversationId(...)` and keeps a browser-local recent-conversation list to help recover chats across sessions. After login, `/conversations/claim_many` can attach anonymous conversations to the account.
3. Selecting a project calls `activateProject`, which calls `loadProjectDetail` once. Creating a project prepends it to `projects[]` and activates it once. Opening a chat from another project can update the active project, while opening an unassigned chat preserves the current project selection.
4. During project chats, the reported validation observed stored decisions, preferences, tasks, and rolling summaries. It also observed a project file producing a file-derived memory item.
5. A later chat in the same project retrieved relevant earlier memory and used it in its response. The implementation details between retrieval and model invocation were not documented in the chats.

## 3. Repo & Folder Structure

The supplied working directory is `/Users/trentderosa/Library/CloudStorage/OneDrive-Personal/Cortex Engine`.

| Path or identifier | Role |
| --- | --- |
| `cortex_engine/web/index.html` | Main web page and the confirmed location of the sidebar, project interaction, frontend auth bootstrap, and conversation recovery changes. |
| `CORTEX_PROGRESS.md` | Architecture writeup and phased upgrade plan. Reported committed. |
| `CODEX_HANDOFF.md` | Prior agent handoff with the recommended virtual environment recovery and test steps. Reported committed. |
| `pytest.ini` | Pytest configuration. Reported scaffolded and uncommitted at the pause. |
| `tests/conftest.py` | Shared pytest setup. Reported scaffolded and uncommitted at the pause. |
| `tests/test_auth.py` | Auth test scaffold. Reported scaffolded and uncommitted at the pause. |
| `tests/test_conversation_isolation.py` | Conversation isolation test scaffold. Reported scaffolded and uncommitted at the pause. |
| `validate_workspace_memory.py` | Validation script updated to report what was stored and what later chats retrieved. Its repository-relative location was not captured in the chats. |
| `.venv/` | Gitignored Python virtual environment. Reported partially rebuilt at the pause. |
| `feature/cortex-chat-upgrade` | Upgrade branch created from the latest deployment-config commit available at the time. Reported ready to push and unpushed at the pause. |
| `Context Handoff/CONTEXT_HANDOFF.md` | This handoff. |

The chats do not identify the backend module paths, dependency manifest, database or migration files, or deployment configuration paths.

## 4. Current Status

### Reported working

- The sidebar has a dedicated scrolling region so Past Conversations, My Notes, and the project list remain accessible at normal viewport heights. The project creator has a **New** toggle and opens automatically when there are no projects.
- Project activation was changed to load project detail once. The previous activation path reentered the workspace refresh and fetched detail twice. Project creation now inserts the new item into `projects[]` and activates it once, replacing a path that fetched the list three times.
- Opening a conversation with no `workspace_id` no longer clears the active project. Opening a conversation that belongs to a different project can update the active selection.
- Startup ordering, shared cookie-aware requests, conversation ID persistence, browser-local conversation recovery, and bulk anonymous conversation claiming were implemented.
- An end-to-end project memory run reported **four of four scenarios passing** and required no further backend fix during that run. The chats preserve details for two scenarios:
  - **Continuity across chats in the same project.** A later chat recalled the Apollo dashboard launch date of May 1, the rollout-plan task, and the direct tone preference. No file context was retrieved in this scenario.
  - **File recall across chats in the same project.** `apollo_notes.txt` contained an approved $50k budget and a preference for a direct, concise brand voice. Validation reported a file-derived memory item and subsequent retrieval of that project context.
- The validation script was updated to show stored memory and retrieved context alongside the assistant answer.

### Partial, broken, or unverified

- At the recorded pause, `.venv` was likely unusable. It originally pointed to a stale Python 3.11 interpreter. A rebuild was interrupted after a `pydantic` / `pydantic-core` dependency conflict. A clean dependency reinstall was the next planned action.
- The pytest configuration and auth and isolation test files had been scaffolded. The chats do not record a successful run of that new suite.
- The names, inputs, and expected results for the other two project memory scenarios are missing from the chat record. The four passing scenarios alone are insufficient to determine whether the run covered cross-project or cross-account isolation.
- The recorded branch and commit status may have changed. The chats do not establish whether the test files were subsequently committed or whether the branch was pushed or deployed.

## 5. Key Decisions & Constraints

- **Projects are the unit of continuity.** Chats, files, and remembered context belong to a project workflow. Project selection should survive opening a chat that has no project assignment.
- **Project navigation should avoid redundant requests.** `activateProject` owns the single project-detail load. Project creation updates the existing client list before activation. These changes addressed duplicate detail fetches and repeated list refreshes.
- **Authentication establishes the session before dependent data loads.** The shared `apiFetch(...)` helper keeps cookie handling consistent, and auth bootstrap runs before history and project loading to avoid startup races.
- **Conversation recovery spans sessions.** Use `setConversationId(...)` for the current conversation, the browser-local recent list for recovery, and `/conversations/claim_many` to claim anonymous conversations after login.
- **Validate memory at storage and retrieval.** The memory script reports what was stored, what was brought into a later chat, and what the assistant recalled. An answer that sounds right by itself does not demonstrate where its context came from.
- **Superseded 2026-12-26: local-first / privacy-first is now locked (see section 0). Retention policy and budget limits are still unspecified.** Original note: The chats do not establish retention policy, whether app data can leave the machine, a model spending cap, or required providers. The $50k amount was scenario data. The local coding model is part of the proposed development team and does not establish an app runtime requirement.

## 6. How to Run & Test

The commands below inspect the checkout and run pytest when a working environment is available. The chats do not provide a confirmed dependency install command, application build or start command, or memory validator invocation. Read `CODEX_HANDOFF.md` and confirm those commands against the checkout before restoring `.venv`.

### Inspect the checkout

```sh
cd '/Users/trentderosa/Library/CloudStorage/OneDrive-Personal/Cortex Engine'
git branch --show-current
git status --short --branch
git log -5 --oneline
cat "Context Handoff/CODEX_HANDOFF.md"
rg --files -g 'validate_workspace_memory.py' -g 'pytest.ini'
```

### Check the environment and run pytest

After confirming the intended Python version and installing the repository's declared dependencies, use the environment's interpreter directly.

```sh
.venv/bin/python --version
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q tests/test_auth.py tests/test_conversation_isolation.py
.venv/bin/python -m pytest -q
```

A successful setup should run the interpreter, pass `pip check`, collect the expected tests, and complete the targeted and full pytest runs. Record skip counts and reasons alongside failures. These are standard pytest invocations for the reported paths. Their successful execution has not been established in the chats.

### Run the project memory validation

Locate `validate_workspace_memory.py`, then inspect its entry point and the handoff for the required invocation, server state, credentials, and data setup. Record each scenario's result along with the stored entries, retrieved context, any file context, and the assistant response. Use the Apollo decision and file-recall scenarios as reference cases.

No automated performance benchmark, latency threshold, or benchmark result was documented.

## 7. Next Priorities

| Order | Task | Done when | Agent fit |
| --- | --- | --- | --- |
| 1 | Reconcile the checkout with the recorded handoff and restore `.venv`. | The active branch and worktree state are recorded, the intended Python version and dependency source are identified, `.venv` starts, and `pip check` passes. The install command is reproducible from the repository. | Tight, verifiable task for a local model loop. |
| 2 | Run and stabilize the auth and conversation isolation tests. | The two reported test modules collect and run, expected behaviors are clear from the assertions, and the full suite result is recorded. Review coverage of anonymous claims and ownership boundaries and make any gaps explicit. | Tight, verifiable coding task for a local model loop. |
| 3 | Re-run the project memory validator and identify all four scenarios. | Every scenario has a name, reproducible invocation, and outcome. Stored and retrieved context can be inspected for each case. Same-project recall and file recall are reproduced, and any isolation coverage is explicitly identified. | Tight, verifiable task for a local model loop once setup is known. |
| 4 | Verify the project and conversation flows through the web UI. | A project activates with one detail load, a newly created project appears and opens without a list refetch, an unassigned chat preserves project selection, and startup loads auth before dependent data. Login recovery is checked against the expected conversation history. | Tight, verifiable task for a local model loop with browser access. |
| 5 | Resolve the runtime and privacy decisions needed for broader deployment. | A maintainer confirms the supported runtime, model or API provider, data egress, storage and retention rules, ownership boundaries, and any budget limits. The decisions are recorded before related architecture changes are assigned. | Broader architecture task for Claude and the local model team. |

## 8. Open Questions

- Which Python version and dependency manifest should a clean checkout use? What caused the `pydantic` / `pydantic-core` conflict, and does it reproduce with the declared dependencies?
- What are the exact application startup and deployment commands? Which database or storage services, environment variables, and migrations are required?
- Which model or API provider handles chat and memory? How are memory entries extracted, stored, scoped, retrieved, and combined with instructions?
- What did the other two project memory scenarios cover? Which checks verify isolation across projects and accounts, including files and anonymous conversation claims?
- Is `workspace_id` still the canonical backend identifier for a project? Is it part of a persisted or public API contract that a future rename would need to preserve?
- Which project files, prompts, and memory entries may leave the machine? What retention, deletion, local-only, and spending requirements apply?
- Is `feature/cortex-chat-upgrade` still the correct branch to continue from, and what is its current relationship to the remote and deployed version?
