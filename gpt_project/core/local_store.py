"""What the local agent keeps: each project's folder, its proposed changes, and the steps behind an answer.

These tables are created the first time local-only mode uses them. A hosted database never gets them.
"""
import json
from typing import Callable

from .database import utc_timestamp
from .local_workspace import Change

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS local_folders (
        workspace_id TEXT PRIMARY KEY,
        path TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS local_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        root TEXT NOT NULL,
        kind TEXT NOT NULL,
        path TEXT NOT NULL,
        old_text TEXT NOT NULL,
        new_text TEXT NOT NULL,
        reason TEXT NOT NULL,
        diff TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        decided_at DATETIME
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS local_agent_steps (
        message_id INTEGER PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        steps TEXT NOT NULL
    )
    """,
)


class LocalStore:
    def __init__(self, db):
        self.db = db
        with db.connect() as conn:
            db.begin_schema_change(conn)
            for table in _TABLES:
                db.create(conn, table)

    def get_folder(self, workspace_id: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT path FROM local_folders WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return row["path"] if row else None

    def set_folder(self, workspace_id: str, path: str | None) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_folders WHERE workspace_id = ?", (workspace_id,))
            if path:
                conn.execute("INSERT INTO local_folders (workspace_id, path) VALUES (?, ?)", (workspace_id, path))

    @staticmethod
    def add_turn(conn, workspace_id: str, conversation_id: str, message_id: int, root: str, steps: list[dict], changes: list[Change]) -> None:
        """Runs on the connection that saves the answer, so an answer is never saved without its changes."""
        conn.execute(
            "INSERT INTO local_agent_steps (message_id, conversation_id, steps) VALUES (?, ?, ?)",
            (message_id, conversation_id, json.dumps(steps)),
        )
        for c in changes:
            conn.execute(
                "INSERT INTO local_changes (workspace_id, conversation_id, message_id, root, kind, path, old_text, new_text, reason, diff)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (workspace_id, conversation_id, message_id, root, c.kind, c.path, c.old_text, c.new_text, c.reason, c.diff),
            )

    def list_changes(self, conversation_id: str) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM local_changes WHERE conversation_id = ? ORDER BY id", (conversation_id,)).fetchall()
        return [dict(row) for row in rows]

    def get_change(self, workspace_id: str, change_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM local_changes WHERE id = ? AND workspace_id = ?", (change_id, workspace_id)).fetchone()
        return dict(row) if row else None

    def decide(self, change_id: int, status: str, act: Callable[[], None] = lambda: None) -> bool:
        """Settle a pending change and run act. False if it was settled already. If act fails, the change stays pending."""
        with self.db.connect() as conn:
            # First, because it locks the row: of two clicks, or two tabs, only one gets to act.
            settled = conn.execute(
                "UPDATE local_changes SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
                (status, utc_timestamp(), change_id),
            )
            if not settled.rowcount:
                return False
            act()
            return True

    def get_steps(self, conversation_id: str) -> dict[int, list[dict]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT message_id, steps FROM local_agent_steps WHERE conversation_id = ?", (conversation_id,)).fetchall()
        return {row["message_id"]: json.loads(row["steps"]) for row in rows}

    def forget_conversation(self, conversation_id: str) -> None:
        with self.db.connect() as conn:
            for table in ("local_changes", "local_agent_steps"):
                conn.execute(f"DELETE FROM {table} WHERE conversation_id = ?", (conversation_id,))
