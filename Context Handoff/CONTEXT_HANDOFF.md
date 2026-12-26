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
- **Gap to close:** the current backend is built on the OpenAI SDK
  (`gpt_project/core/llm_wrapper.py`), and `render.yaml` deploys to Render with
  `OPENAI_API_KEY`. Nothing is wired to Ollama yet. Ollama's OpenAI-compatible endpoint
  (`http://localhost:11434/v1`) is the likely low-churn path; to be designed before coding.
- Coding team: Claude = Lead/Architect/final Reviewer; local Ollama `qwen4:35b-a3b` workers
  via `scripts/local_team.py --role coder|tester|reviewer` (planned, not built). Details in
  root `CLAUDE.md`.

## 0.1 Verified checkout state (2026-12-26, macOS)

- Branch `feature/cortex-chat-upgrade`, tracking `origin/feature/cortex-chat-upgrade`, not
  ahead/behind. Latest commit `a179c1d Add pytest config and tests`, so **the pytest scaffold
  (`pytest.ini`, `tests/conftest.py`, `tests/test_auth.py`,
  `tests/test_conversation_isolation.py`) is committed and pushed**. Section 3/4 below calling it
  uncommitted is out of date.
- **The 10 "modified" files are line-ending changes only, not real work.**
  `git diff --stat` shows 7,876 insertions / 7,876 deletions across:
  `app.py/knowledge/GPTtextfile.txt`, `gpt_project/api.py`, `gpt_project/cli.py`,
  `gpt_project/core/{chat_service,config,llm_wrapper,retriever,storage}.py`,
  `gpt_project/web/index.html`, `openai_assistant.py`. With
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
  `requirements-dev.txt`; backend is FastAPI (`gpt_project/api.py`) with SQLite
  (`gpt_project/core/storage.py`); start command is `python run_api.py`; deployment is
  `render.yaml` / `Dockerfile`.

## Next priorities (current; supersedes section 7 items 1–2)

1. Pin dependencies: `requirements.txt` is all `>=` ranges. Generate a lock
   (`uv pip compile requirements-dev.txt -o requirements-dev.lock`) so Mac, Windows and Render
   resolve the same versions.
2. Design the local-first LLM layer: Ollama provider (`qwen4:35b-a3b`) behind
   `llm_wrapper.py`, a local-only mode flag, no silent fallback to OpenAI or web search, with tests
   that assert zero external calls in local-only mode. Plan first, then code.
3. Build `scripts/local_team.py --role coder|tester|reviewer` against Ollama's local API.
4. Re-run and document the four project-memory validator scenarios (section 7 item 3).
5. Replace FastAPI `on_event` with lifespan (clears the 6 deprecation warnings).

## Changelog (newest first)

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
| Web frontend | HTML and JavaScript in `gpt_project/web/index.html`. The frontend tracks active projects and conversations and uses a shared `apiFetch(...)` helper. | Frontend build tooling, if any. |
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
| `gpt_project/web/index.html` | Main web page and the confirmed location of the sidebar, project interaction, frontend auth bootstrap, and conversation recovery changes. |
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
cat CODEX_HANDOFF.md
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
