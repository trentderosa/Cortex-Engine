import os
from typing import Mapping

import uvicorn

from cortex_engine.core.config import LLM_SETTINGS  # also loads .env


def bind_host(local_only: bool, env: Mapping[str, str]) -> str:
    """Local-only mode is reachable from this machine only, whatever HOST says."""
    if local_only:
        return "127.0.0.1"
    return (env.get("HOST") or "").strip() or "0.0.0.0"


if __name__ == "__main__":
    reload_enabled = os.getenv("UVICORN_RELOAD", "false").strip().lower() == "true"
    host = bind_host(LLM_SETTINGS.local_only, os.environ)
    port = int(os.getenv("PORT", "8000"))
    # Live Voice keeps an answer open for as long as it listens. Without a limit, Ctrl+C would wait for it.
    wait = 3 if LLM_SETTINGS.local_only else None
    # The scheduler of the routines (core/local_routines.py) runs only here, and never in hosted mode.
    os.environ["RUN_ROUTINES"] = "true" if LLM_SETTINGS.local_only else "false"
    uvicorn.run("cortex_engine.api:app", host=host, port=port, reload=reload_enabled, timeout_graceful_shutdown=wait)
