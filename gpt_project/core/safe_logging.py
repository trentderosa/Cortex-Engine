"""Exception logging without exception messages.

An exception message can quote whatever was being processed (a chat message, document text, a
database value). See CLAUDE.md "Privacy rule": logs keep the type and code location only.
"""
from __future__ import annotations

import logging
import os
import traceback

MAX_FRAMES = 8
MAX_CHAIN = 4

# uvicorn.error matters most: uvicorn prints its own traceback for any exception that escapes the app.
DEFAULT_LOGGERS = ("trent_gpt_api", "cortex.chat", "cortex.search", "uvicorn.error", "asyncio")


def _describe(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)[-MAX_FRAMES:]
    where = " < ".join(f"{os.path.basename(f.filename)}:{f.lineno} in {f.name}" for f in reversed(frames))
    return f"{type(exc).__name__} at {where}" if where else type(exc).__name__


def safe_trace(exc: BaseException) -> str:
    """Types and locations of an exception and its causes, innermost frame first. Never the message."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < MAX_CHAIN:
        seen.add(id(current))
        parts.append(_describe(current))
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return " | caused by ".join(parts)


class SafeExceptionFilter(logging.Filter):
    """Swap a record's traceback for safe_trace(). Other records are untouched, except asyncio's."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "asyncio" and record.levelno >= logging.WARNING:
            # asyncio builds its message from reprs of tasks and callbacks, which quote the exception.
            record.msg, record.args = "asyncio reported a problem (details withheld)", ()
        exc = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
        if exc is not None:
            # Drop args too: they may hold the exception itself.
            args = record.args if isinstance(record.args, tuple) else ()
            if any(isinstance(arg, BaseException) for arg in args):
                record.args = tuple(type(a).__name__ if isinstance(a, BaseException) else a for a in args)
            record.msg = f"{record.getMessage().rstrip()} exc={safe_trace(exc)}"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


def install_safe_exception_logging(names: tuple[str, ...] = DEFAULT_LOGGERS) -> None:
    for name in names:
        target = logging.getLogger(name)
        if not any(isinstance(f, SafeExceptionFilter) for f in target.filters):
            target.addFilter(SafeExceptionFilter())
