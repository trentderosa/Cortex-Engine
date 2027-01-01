# Cortex Engine

[![CI](https://github.com/trentderosa/Cortex-Engine/actions/workflows/ci.yml/badge.svg)](https://github.com/trentderosa/Cortex-Engine/actions/workflows/ci.yml)

Cortex Engine is an AI workspace that runs on your own Mac. Projects keep their documents, memory and chats together, and a local model (through [Ollama](https://ollama.com)) answers from them with citations. The same model can work as a coding agent: it edits a project folder, runs the tests in containers without network, and opens pull requests. It can also use a browser in a Linux VM, or the Mac itself.

Edits, commands, GitHub actions, sending something through a connector, and sending or submitting something in the VM's browser wait for a click on an approval card. Searching a website needs none. Some opt-in settings need fewer clicks: "Always allow" for one sandbox command, Full Autonomy for code and GitHub work, Auto sign-in for a saved login, and Mac Control, which acts at once in ordinary apps. [What that means](#trust-boundaries-and-limitations) is described below.

The same codebase also runs as a hosted web app: **[cortex-engine.com](https://cortex-engine.com)**. That version uses a hosted model and has the workspace only, none of the agent features.

It is a FastAPI backend, one page of plain JavaScript, and SQLite or Postgres. There is no agent framework: the loop, tools, approvals and sandboxes are in this repo.

## Architecture

One setting, `LOCAL_ONLY`, decides which of two paths a server takes. It is `true` by default.

```mermaid
flowchart TB
    subgraph local["Your Mac: LOCAL_ONLY=true (default)"]
        page["Page at 127.0.0.1"] --> app["FastAPI app<br/>binds 127.0.0.1 only"]
        app --> ollama["Ollama<br/>local model"]
        app --> sqlite[("SQLite")]
        app --> voice["Whisper and macOS say<br/>Dictate, Live Voice"]
        app --> card{"Approval card"}
        card -->|commands| box["Command containers<br/>--network none"]
        card -->|push, pull request, merge| gh["GitHub<br/>opt-in per project"]
        app -->|"reads at once, acts after a card"| vm["Linux Desktop VM<br/>has internet, sees no Mac folder"]
        app -->|"acts at once, risky apps and buttons need a card"| mac["Mac Control, opt-in<br/>real screen, mouse, keyboard"]
    end

    subgraph hosted["cortex-engine.com: LOCAL_ONLY=false"]
        visitor["Browser"] --> web["The same FastAPI app<br/>on Render"]
        web --> llm["OpenAI API"]
        web --> pg[("Postgres<br/>on Supabase")]
        web --> search["Web search, quotes, weather"]
        web --> no["Local-only routes: 403"]
    end
```

- **Local.** Answers are made on the machine, and the app sends prompts, documents and memory to no other service. What does leave is what you have the agent do elsewhere: text it types into a website, or commits it pushes. There is no fallback to a hosted model or to web search: if Ollama is down, you get an error. Cloud models served through Ollama are refused too.
- **Hosted.** Every route for folders, sandboxes, the desktop, the Vault, voice, Mac Control, Connectors and Routines answers `403`. Their system packages are in a separate lock file (`requirements-local.txt`) that Render and Docker never install.
- **Locally, too, those routes are strict.** They check that a request comes from this computer and from the app's own page, so another website open in your browser can't reach them.

## What it does

| | |
| --- | --- |
| **Cortex** | Projects with documents (PDF, Word, PowerPoint, text), citations down to the page or slide, and memory that you can read, correct and delete. |
| **Cortex Code** | Reads and edits one project folder, runs its tests, and handles branches, commits, pull requests and failed CI checks. Merging needs passed checks and a clean review of exactly that commit. |
| **Workers** | Large tasks go through a Planner, Coder, Tester and Reviewer, one after the other. Each has its own context and tools. Tests count as passed by their exit code, not by what the model says. |
| **Sandboxes** | C, Java, Python and Node commands run in throwaway Linux VMs through Apple's `container` tool: no network, read-only system, all capabilities dropped, limits on CPU, memory, processes and time. |
| **Linux Desktop** | A VM with Chromium that you watch and control on the page. The agent reads the page's text there. For what the text can't show, it looks at a picture of the VM's screen and uses the VM's mouse and keyboard. |
| **Mac Control** | The agent uses real Mac apps. It finds buttons through macOS Accessibility first and looks at a picture only if it has to. A pink pointer shows each click before it happens. Simple commands such as "pause the music" or "open Google Chrome" are done at once, without the model. |
| **Connectors** | The agent looks things up in Gmail, Google Calendar, Google Drive and GitHub, or in any other [MCP](https://modelcontextprotocol.io) server that you add. Reading happens at once. Sending, creating and deleting wait on a card that shows every detail. |
| **Routines** | Questions that Cortex answers by itself daily, weekly, every few minutes or on a cron schedule, each in its own chat, for example "Which unread emails need an answer?". A routine only reads. What would send or change something waits on a card. It runs while the app is running and steps aside when you use the model. |
| **Dictate and Live Voice** | Speech to text with Whisper on the CPU. Live Voice listens in the app, so it works while another app is in front. It does what you say silently. With **Speak replies** on, macOS's own `say` reads a short answer aloud. |

## Trust boundaries and limitations

These run with different levels of isolation, and the difference matters.

**Isolated from your Mac**
- *Command sandboxes* start with `--network none`. They get a copy of the project folder that filters out sensitive file paths, such as `.env` and key files, and what they write is thrown away. The filter goes by the path and not the content: a password inside an ordinary source file is copied too. Installing packages is a separate step that has internet access but sees only the package names.
- *The Linux Desktop* has internet access, because that is its purpose, but mounts no Mac folder and publishes no port. Its browser is set to block addresses of this Mac and the home network.

**On your real Mac**
- *Mac Control is not a sandbox.* It moves the real mouse and types on the real keyboard. It is off until you switch it on, again for every chat. The server holds the one account and chat it is on for and refuses every other.
- In ordinary apps it clicks without asking. Buttons that send, pay or delete, and apps such as Terminal, Mail, Messages and System Settings, need a card.
- It stops when the cursor is in a password field, when macOS reports secure input, when a password manager is on the screen, and when macOS shows a dialog of its own. It does not recognise a password that is on the screen as ordinary text, for example in a note. The picture of it goes only to the local model.
- Moving the mouse into the top left corner stops it and Live Voice at once.

**What to know before you rely on it**
- Whether a click has consequences is decided from what macOS and the page say about it. A badly labelled button can get past that.
- Web pages can try to instruct the agent. In the VM, limits on addresses and approval cards contain that. Mac Control has less protection: once a page is open in your own Chrome, the agent can click and type there without a card, so a malicious page could get it to send something that is on the screen. Use it with pages you trust.
- A connector's server decides itself which of its tools it calls read-only, and those run without a card. A server on your Mac runs with your rights. Add only servers you trust. What the agent looks up is sent to that service, and a mail or document it reads can try to influence what it looks up next.
- *Full Autonomy* lets the agent edit, run commands, push, open pull requests and merge in one project without a card. Merges still need passed checks and a clean review. Folder limits, protected branches, the search for secrets and the sandbox stay. Mac Control, connectors and browser actions keep their cards.
- Answers are as good as the local model. The default needs a Mac with plenty of memory.
- Live Voice hears everything in the room, also music and videos, and sends what it understands. It is deaf while Cortex works or speaks, so use Stop to interrupt it.
- The agent features need macOS on Apple silicon. The workspace runs elsewhere too.

## Quickstart

You need Python 3.11, [uv](https://docs.astral.sh/uv/) and Ollama.

```sh
git clone https://github.com/trentderosa/Cortex-Engine.git
cd Cortex-Engine
uv venv --python 3.11 ~/.venvs/cortex-engine
uv pip install --python ~/.venvs/cortex-engine/bin/python -r requirements-dev.txt

ollama pull qwen4:35b-a3b          # or set LLM_MODEL to a model you have
LOCAL_ONLY=true ~/.venvs/cortex-engine/bin/python run_api.py
```

Open <http://127.0.0.1:8000>. The optional parts have their own setup: `scripts/setup_dictation.py` for Dictate and Live Voice, `scripts/setup_mac_control.py` for Mac Control, `scripts/setup_google_mcp.py` for Gmail, Calendar and Drive (once, with your own free Google OAuth client; the script explains each step), and Apple's [`container`](https://github.com/apple/container) for the sandboxes and the desktop.

Run the tests. They use a scripted model and a temporary database, and need neither Ollama nor an API key:

```sh
~/.venvs/cortex-engine/bin/python -m pytest -q -p no:cacheprovider
```

## Tests and CI

GitHub Actions runs the whole suite twice on every pull request, once on SQLite and once on Postgres 16. Both have to pass before a merge. As of December 31, 2026, there are **4,692 tests**. On a Mac all of them pass on both databases. In CI, which runs on Linux, **4,676 pass** and 16 are skipped, because they need a Mac's file system or the optional local packages.

The privacy rules are tested as well: in local-only mode the HTTP clients are replaced and the tests check that nothing was called. The scripts named `scripts/live_*` check the parts that need a real model, VM, browser or screen, and are run by hand.

## Where things are

| Path | |
| --- | --- |
| `cortex_engine/api.py` | Routes, sign-in, and the checks that keep local features local |
| `cortex_engine/core/` | Chat, retrieval, agent loop, sandboxes, desktop, Mac Control, connectors, routines, voice |
| `cortex_engine/web/index.html` | The whole front end |
| `tests/` | Unit and page tests |
| `DEPLOYMENT.md` | Environment variables and hosting |
| `CLAUDE.md`, `Context Handoff/` | Rules and running notes for the AI agents that help build this |

A folder `knowledge/` with `.txt` or `.md` notes is optional. Every chat can use what is in it. On a hosted server, that includes visitors' chats.

## License

[MIT](LICENSE)
