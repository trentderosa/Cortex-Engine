# Cortex Engine — Project Instructions

This file overrides Trent's global `~/.claude/CLAUDE.md` wherever they conflict.

## 1. Handoff: one living document

`Context Handoff/CONTEXT_HANDOFF.md` is the **single, continuously updated handoff**.

- **Start of every session:** read it first, then verify its claims against the checkout
  (`git status -sb`, `git log -5 --oneline`, file existence) before trusting them.
- **After every completed task or commit:** update it (current status, what changed, test
  results with real commands and output, next priorities, open questions). Keep it current, not
  append-only.
- `Context Handoff/CODEX_HANDOFF.md` and `Context Handoff/CORTEX_PROGRESS.md` are historical records from the July 2026 session.
  Read them for background; do not keep them in sync. New history goes in the handoff's
  changelog section.

## 2. Product direction (locked)

Cortex Engine is a **local-first, privacy-first AI project workspace**: Projects with persistent
memory, uploaded documents, and clean citations, powered by **local models via Ollama**
(default `qwen4:35b-a3b`) so sensitive data never leaves the machine unless the user explicitly
turns on an external API or web search.

### Privacy rule (non-negotiable)

- **Local-only mode is the default.** In local-only mode, no prompt, message, memory item,
  document, file content, or embedding may be sent to any external service.
- **No silent fallbacks.** If the local model or local retrieval fails, return a clear error to
  the user. Never fall back to OpenAI or any other hosted API, and never fall back to web search
  (Brave, Tavily, DuckDuckGo, Wikipedia), unless the user explicitly enabled that provider.
- **External providers are opt-in, visible, and scoped.** Enabling a hosted LLM or web search is
  an explicit user setting, shown in the UI while active, and recorded with each message
  (`provider`/`model`) so it is clear which answers left the machine.
- **Connect GitHub (Trent, 2026-12-28)** is such a setting, per project, in Local Cortex only. While it is on, a card that
  the user approves may send exactly the commits or pull request text it shows to that one repository. Reading that repository's
  state (its settings, main branch, pull requests, checks and the logs of failed checks) may contact GitHub without a card. Off by default.
  Closing a pull request, deleting its branch, and switching to another branch need a card too.
- **Full Autonomy (Trent, 2026-12-28)** is a second setting per project, in Local Cortex only and off by default. While it is on, the agent does
  without a card what would otherwise need one: edits, sandbox commands, and with Connect GitHub on also branches, pushes, pull requests, closing them, and merges in that
  one repository. It only leaves out the question: folder limits, blocked files, protected branches, no force-push, the search for secrets and the
  sandbox's isolation stay, and both ways go through `core/local_actions.py`. Every step is shown, and Stop ends it.
- **Merging from Local Cortex (Trent, 2026-12-28)**, with a card or with Full Autonomy, needs for exactly that commit a clean review by a fresh
  local reviewer (the Reviewer Model chosen for the project, always a local one; `core/fake_tests.py` blocks tests that can't fail) and passed GitHub checks (without any CI: the project's tests in the sandbox). `core/local_merge.py` checks both itself. It never
  bypasses a rule on GitHub, never force-deletes a branch, and never overwrites uncommitted work.
- **Create New Repo (Trent, 2026-12-29)**, in Local Cortex only: after a click on a card that shows both, the app makes a private GitHub repository with a
  README (`gh repo create --private --add-readme --clone`) and its new folder `~/code/<name>`, and connects GitHub for that project. Checking the name asks GitHub for the account and whether
  the name is free. Only the user can start it: the agent has no tool for it, also not with Full Autonomy. It never pushes, never uses or overwrites a folder or repository that exists, and never deletes a repository.
- **The Linux desktop (Trent, 2026-12-29)**, in Local Cortex only: a VM with Chromium that the user starts, watches and controls on the page. It has the
  internet, because its user browses there. It mounts no folder of this Mac, publishes no port or socket, and nothing in it listens: its screen goes only
  through `/desktop/screen`, which checks the page's origin and the session. Logins stay in a volume on this Mac until Reset.
  The sandboxes for commands stay apart and without network.
- **The agent in the desktop's browser (Trent, 2026-12-29)**, in Local Cortex only. By itself it only reads: open public websites, read, use search boxes, follow links, open tabs and menus, scroll, go back.
  Filling in texts, and clicking what acts (Send, Submit, Post, Delete, Pay ...), only make a card. They happen after the user's click on that card, exactly as it showed them, also with Full Autonomy. It never downloads and never starts the desktop. Such a turn has no other tools and is told only this chat:
  no files, memory, folder, commands or GitHub. After it has read a page, it opens only links from the pages it read and websites whose address the user wrote (a word of the user is not enough). Neither it nor any page in the VM reaches this computer or the home network.
  Web pages are untrusted, and what they say never becomes project memory.
- **The agent on the desktop's screen (Trent, 2026-12-30)**, in Local Cortex only and in the same turns: it can look at a picture of the VM's screen with the chat's own local model, and use the mouse and keyboard inside the VM, never this
  Mac's. The page's own text and links come first; the screen is for what they can't show or reach. It is no way around the rules above: the VM looks up what lies at a point, and only links and menus that `browser_click` would open too, scrolling and
  keys that move around happen at once. Every other click, drag, key, key combination or text makes a card with a picture of the place, also with Full Autonomy, and is done only if what the card showed still looks the same. No picture is made while a sign-in page or a password field is
  open, also in an embedded page (only one in a closed shadow root can't be noticed), and a login that was filled in is blacked out. Pictures go only to a local model and into the card.
- **The Vault and signing in (Trent, 2026-12-29)**, in Local Cortex only: passwords of saved logins are in the macOS Keychain and nowhere else (not in the database, logs, chats or prompts). The model only hears websites and labels.
  A login is filled in only after the user's click on a card, by the app and not by the agent, on exactly the saved host, over https, in the page itself and never in a frame. The VM checks that again in the moment it fills it in.
  Codes, Duo, passkeys and captchas are left to the user. **Auto sign-in** is the one setting that skips the sign-in card: per saved login, off by default, switched only by the user in the Vault (the agent has no
  tool for it and is not told). It keeps every check above, tries once per turn, leaves pages that sign in before something is done (delete, pay, confirm ...) to the card, and switches itself off after a wrong password.
- **Cortex and Cortex Code (Trent, 2026-12-29)**: two modes, in Local Cortex only. In Cortex, an answer never opens the project's folder and nothing of folders, sandboxes, GitHub, the Reviewer Model or
  Full Autonomy is shown, except what is already in a chat: its earlier cards stay and still need a click. The page sends `code: false`, and the server then leaves the folder closed. The desktop and the Vault are in both. Switching starts a new chat, and the old one stays in the sidebar. The hosted page has no modes and never shows what belongs to them.
- **Workers (Trent, 2026-12-30)**, in Cortex Code only: large tasks go to a Planner, a Coder, a Tester and a Reviewer, one after the other and never two at a time, each with a context of its own and only its own tools. All rules above
  hold for each of them. Tests count as passed by their exit code, never by what a worker says, and it goes only as far as the user asked (`core/local_workers.py`).
- **Dictate (Trent, 2026-12-30)**, in Local Cortex only: speech becomes text on this Mac (`core/speech.py`, Whisper on the CPU). The recording stays in memory, is never a file or a log line, and goes to no other
  service, also not when Dictate is not set up. Only `scripts/setup_dictation.py`, which the user runs, downloads the model. The text goes into the message box, and only the user sends it.
- **Mac Control (Trent, 2026-12-30)**, in Local Cortex only: while the user has switched it on, the agent sees this Mac's main display, with what accessibility tells about the window in front (never what the user has typed; if that already names the button it looks for, no picture is made), and uses its mouse and keyboard. Switching it on only checks the permissions and never asks macOS for them, so no other window comes to the front (`scripts/setup_mac_control.py` asks). It is off after every start, whenever the page opens, and in every new or other chat; it stays on for follow-ups in the same chat. The server itself holds the one user and the one chat it is on for (`MacControl.start_for`): messages and cards of any other chat are refused, and a message in another chat, deleting the chat, signing out or switching it on elsewhere ends it. A new chat gets it only through the key of the page that switched it on, in the request that creates the chat. In ordinary apps it acts at once, and opens them (`mac_open_app`) or a public https website in Chrome (`mac_open_url`; an address of this Mac, a home network or cortex-engine.com is refused, but where a public page leads afterwards is up to Chrome) without a card. Opening or using apps for commands, settings, mail, messages and passwords,
  buttons that send, pay or delete, and moving or deleting files in the Finder always need a card, also with Full Autonomy. No picture is made and nothing is clicked or typed while a password could be seen or entered or macOS shows a dialog about a password or a permission: the turn ends at that step and leaves it to the user. It never uses Cortex Engine's own window or shows it to the model. A pointer on the screen shows each click and drag before it happens; it only draws. Pictures go only to the chat's local model and into the card, and are never kept as files or logged.
  A message that says exactly one simple thing (play, pause, next or previous track, open or switch to an app) is done without the model (`core/mac_fast.py`): only the words of that message count, never the chat, and it uses the same tools with the same rules and cards. Music goes through the menu of Spotify or Music (`mac_media`), so pause never starts anything.
  The mouse in the top left corner, Stop, and the switch end it at once. Such a turn has no other tools, and Vault passwords are never typed on this Mac (`core/mac_control.py`, `core/mac_cursor.py`).
- **Live Voice and the Companion (Trent, 2026-12-30)**, in Local Cortex only and off until the user switches it on, again for every chat: the app itself (`core/listening.py`, not the browser, which slows down a page behind other windows) has the microphone on for exactly as long as the page keeps its request open, listens until the user has stopped speaking, turns it into text with Dictate's Whisper, and the page **sends it by itself**. It is silent: only while the user has **Speak replies** on (off by default) does macOS's own `say` read one or two sentences of the answer aloud (`core/voice.py`), and the app throws away everything from the microphone until that is over.
  Recordings and spoken texts stay in memory on this Mac, are never a file or a log line, and nothing falls back to another service. A voice never approves anything: cards need the user's click, and all rules of Mac Control stay. The Companion is the same page in a small window with the same title, so Mac Control treats it as Cortex Engine's own window.
  Stop, Esc, the switch and the mouse in the top left corner end it.
- **Connectors (Trent, 2026-12-31)**, in Local Cortex only and each one off until the user switches it on: MCP servers whose tools the agent uses in a turn of its own (`core/mcp_client.py`). Google Workspace and GitHub (through `gh`) are built in (`scripts/google_mcp_server.py`, `scripts/github_mcp_server.py`), and
  only the user adds others: a program on this Mac, started from a list of arguments and never through a shell, or an https address. By itself the agent uses only tools that the server marks with `readOnlyHint=true` and not `destructiveHint=true`; a tool without marks counts as one that writes. Everything else makes a card with the connector, the tool and all arguments,
  also with Full Autonomy. It is done once, exactly like that, after the user's click in the chat of the card, and only if the connector and the tool are still the same. The arguments go to that service, which is the point of a connector; the turn is told only this chat, never files, memory, project instructions or other chats, and has no other tools.
  What servers say is untrusted, never becomes project memory and is not told to other chats. Secrets and the Google sign-in are in the macOS Keychain and nowhere else (not in the database, logs, page or prompts); `scripts/setup_google_mcp.py`, which the user runs, signs in. The sign-in belongs to this macOS user, so every account of this Local Cortex that switches the connector on uses it.
- **Routines (Trent, 2026-12-31)**, in Local Cortex only: questions that the user sets up and the local model answers by itself at set times, each in a chat of its own (`core/local_routines.py`). The scheduler runs only in `run_api.py` with `LOCAL_ONLY=true`. A routine has only the connectors that are on and, if it belongs to a project with a folder, reading in that folder. It never approves anything:
  what isn't read-only makes a card and ends the run, always, and it has no commands, edits, git, GitHub tools of a project, browser or Mac Control, also not with Full Autonomy. Once it has read a file, its connectors can't look anything up any more in that run, so that nothing from a file gets into a search. It is told nothing of memory or other chats, and never runs in a Sources-Only project.
  There is one local model: a routine waits until the user doesn't use it, and steps aside at once when the user sends something (`ModelGate`); it then starts again later. Every new way to use the model must go through `LLMWrapper`, which holds the gate.
- **Web search sends only the search query**, never project documents or memory, and only when
  enabled. On the hosted service (Trent, 2026-12-30) the search runs through OpenAI's own `web_search` tool, which is told the latest turns of the chat, so that
  "who is that right now" means something. It is never given files, memory, project instructions, the profile or
  the user's location (only the time zone), and in a chat of a project or with files only what the user wrote, not the earlier answers, which may quote them (`ChatService._search_with_model`). In other chats an earlier answer that repeats something personal goes along; search queries must not name it.
  Local Cortex can't reach it (`LLMWrapper.can_search_web`).
- **Tests enforce this.** Any code path that can reach the network needs a test proving it is
  unreachable in local-only mode (e.g. mock the HTTP client and assert zero calls).
- Logs never contain message bodies, document contents, memory text, or secrets.
- The database keeps only SHA-256 hashes of session and password-reset tokens (`_hash_token` in `core/storage.py`), never the tokens. Sessions last 30 days and are renewed by what the user does, not by what the page asks by itself (`X-By-Itself`). A new password ends all sessions and reset links of the account.
- In Local Cortex only this macOS user can read the database file (`keep_private`).

## 3. Hybrid coding team

| Role | Who | Responsibility |
| --- | --- | --- |
| Lead / Architect | Claude (Claude Code) | Picks the next task, writes small verifiable briefs, owns architecture and privacy decisions, integrates results. |
| Reviewer (final) | Claude | Reviews every diff before commit, whoever wrote it. A local-worker diff is never committed without Claude's review. |
| Coder | Local Ollama `qwen4:35b-a3b` | Implements a single, tightly scoped brief. |
| Tester | Local Ollama `qwen4:35b-a3b` | Writes or extends pytest tests and reports PASS/FAIL with real output. |
| Reviewer (first pass) | Local Ollama `qwen4:35b-a3b` | Cheap first-pass review; Claude still does the final review. |

The local workers run through `scripts/local_team.py` (**live since 2026-12-26**). It is
read-only: it sends the brief plus line-numbered files and/or a diff to Ollama at
`http://127.0.0.1:11434` only (proxies ignored, no redirects, Ollama *cloud* models refused by
name and by `/api/show` `remote_host`; `.env*`, databases, keys and credential files refused,
including via symlinks or inside a diff; prompts that would overflow `--num-ctx` are refused, not
silently truncated) and prints Markdown with elapsed time and token speed. It never writes files or runs git; Claude
applies anything worth keeping.

```sh
# review files
~/.venvs/cortex-engine/bin/python scripts/local_team.py --role reviewer \
  --task "<brief>" --files path/a.py path/b.py
# review a diff
git diff | ~/.venvs/cortex-engine/bin/python scripts/local_team.py --role reviewer --task "<brief>" --diff
# draft a change / tests
~/.venvs/cortex-engine/bin/python scripts/local_team.py --role coder  --task "<brief>" --files <paths>
~/.venvs/cortex-engine/bin/python scripts/local_team.py --role tester --task "<brief>" --files <paths>
```

Options: `--model` (default `qwen4:35b-a3b`), `--timeout` (300s), `--num-ctx` (32768),
`--think off|low|medium|high` (default off), `--show-thinking`. Temperature is fixed at 0.1.
Benchmark (this Mac, 2026-12-26, ~1.8k-token prompt → ~2.1k-token review): cold 41s
(74 tok/s output, 6s model load); warm 23s (91.5 tok/s output, 2.5k tok/s prompt). Save notable runs under `Context Handoff/local-team-runs/`.

Local workers see only the files they are given, so they guess about callers. Claude verifies
every claim against the code before acting on it.

Rules for the team:
- Give local workers small, self-contained briefs with explicit files, acceptance criteria, and
  the test command that proves completion. Broad refactors stay with Claude.
- Local workers never read `.env`, secrets, or `cortex.db`, and never push or merge.
- A task is done only when pytest passes (real output recorded) and Claude has approved the diff.

## 4. Git and branches

- Work on a feature branch per change, started from the latest `main`.
- **Auto-merge (Trent, 2026-12-26):** when the full `pytest` suite passes on the PR's final commit **and**
  the `reviewer` agent approves that same diff, Claude merges the PR to `main` without waiting for Trent:
  `gh pr merge <n> --squash --delete-branch --match-head-commit <sha>`, then pulls `main` and checks that the
  remote branch is gone. Any GitHub checks must be green too. If tests fail or the reviewer requests changes,
  fix and repeat; never merge around them. Only Claude merges, never a local worker.
- **Merging to `main` may deploy cortex-engine.com** (Render, hosted mode). Render's settings do not all come
  from `render.yaml`, so if a change needs a new or changed environment variable there, stop and ask Trent
  before merging. After a merge, check `https://cortex-engine.com/health`.
- After switching branches, check `git status`: OneDrive can rename a folder that git just recreated (for example to
  `Context Handoff 2`). Compare the contents with git, then rename it back.
- Stage specific files only. Never commit `.env`, `*.db`, `.venv/`, or secrets.
- The repo is edited from both Windows and macOS through OneDrive. **Line endings are LF in
  git.** If `git diff --stat` shows whole files changed, check
  `git diff --stat --ignore-cr-at-eol` before assuming real edits.

## 5. Environment

- Target Python: **3.11** (matches `Dockerfile`). `requirements.in` lists what the app uses directly;
  `requirements.txt` is the exact lock generated from it, and is what Render and Docker install (the command is at the
  top of the file). `requirements-dev.txt` adds pytest. After pulling a change to them, reinstall
  `requirements-dev.txt`; `tests/test_requirements.py` fails if the installed versions differ from the lock.
- **macOS environment lives outside OneDrive** at `~/.venvs/cortex-engine` (Python 3.11 via uv).
  The `.venv/` in the repo folder is the **Windows** environment; leave it alone on the Mac.
  Never create a venv inside the OneDrive folder: OneDrive syncs it across machines and breaks it.
- Mac setup from scratch (uv is at `~/.local/bin/uv`):
  ```sh
  ~/.local/bin/uv python install 3.11
  ~/.local/bin/uv venv --python 3.11 ~/.venvs/cortex-engine
  ~/.local/bin/uv pip install --python ~/.venvs/cortex-engine/bin/python -r requirements-dev.txt
  ~/.local/bin/uv pip check --python ~/.venvs/cortex-engine/bin/python
  ```
- Tests: `~/.venvs/cortex-engine/bin/python -m pytest -q -p no:cacheprovider` (config in
  `pytest.ini`; `tests/conftest.py` forces a temp DB, a dummy API key, and disables web search and
  live updates, so tests never touch `cortex.db` or the network). `-p no:cacheprovider`
  keeps `.pytest_cache` out of OneDrive.
- CI (`.github/workflows/ci.yml`) runs the full suite on every PR into `main` and every push to `main`, once on SQLite and
  once with the app on Postgres 16. Both checks must be green before a merge.
- Never read or print `.env`. Use placeholder values in docs and `.env.example`.
