"""What the local agent keeps: each project's folder, its proposed changes, and the steps behind an answer.

These tables are created the first time local-only mode uses them. A hosted database never gets them.
"""
import json
import uuid
from typing import Callable

from .database import utc_timestamp
from .local_commands import Command
from .local_github import GitAction
from .local_workspace import Change, Snapshot, text_fingerprint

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
    # What an applied change replaced, so that it can be undone. If the change is still pending, the app stopped while applying it.
    """
    CREATE TABLE IF NOT EXISTS local_undo (
        id INTEGER PRIMARY KEY AUTOINCREMENT, -- the order in which changes were applied
        change_id INTEGER NOT NULL UNIQUE,
        before_text TEXT, -- NULL = the change made the file
        after_hash TEXT NOT NULL,
        folders TEXT NOT NULL
    )
    """,
    # Where a project's packages are installed (sandbox.py), for which folder, and what they were made from.
    """
    CREATE TABLE IF NOT EXISTS local_sandboxes (
        workspace_id TEXT PRIMARY KEY,
        root TEXT NOT NULL,
        volume TEXT NOT NULL,
        fingerprint TEXT NOT NULL
    )
    """,
    # One random name for this database, so that it only ever cleans up its own volumes.
    "CREATE TABLE IF NOT EXISTS local_owner (id TEXT PRIMARY KEY)",
    """
    CREATE TABLE IF NOT EXISTS local_commands (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        root TEXT NOT NULL,
        argv TEXT NOT NULL,
        reason TEXT NOT NULL,
        seconds INTEGER NOT NULL,
        with_changes INTEGER NOT NULL,
        status TEXT NOT NULL,
        result TEXT,
        ran INTEGER -- counts up, in the order in which commands ran
    )
    """,
    # Exactly these commands run in a project without asking.
    """
    CREATE TABLE IF NOT EXISTS local_allowed_commands (
        workspace_id TEXT NOT NULL,
        argv TEXT NOT NULL,
        PRIMARY KEY (workspace_id, argv)
    )
    """,
    # The GitHub repository and account the user agreed to for this project, and the folder this was for.
    """
    CREATE TABLE IF NOT EXISTS local_github (
        workspace_id TEXT PRIMARY KEY,
        root TEXT NOT NULL,
        connection TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS local_git_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        root TEXT NOT NULL,
        kind TEXT NOT NULL,
        reason TEXT NOT NULL,
        details TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        result TEXT
    )
    """,
    # What the independent reviewer said about a commit, compared with the place where its branch left the main branch (local_merge.py).
    # Only the app writes it, never the model.
    """
    CREATE TABLE IF NOT EXISTS local_pr_reviews (
        workspace_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        base TEXT NOT NULL,
        head TEXT NOT NULL,
        result TEXT NOT NULL,
        PRIMARY KEY (workspace_id, repo, base, head)
    )
    """,
    # The model that reviews a project's pull requests, if it is not the one that writes the code.
    "CREATE TABLE IF NOT EXISTS local_reviewers (workspace_id TEXT PRIMARY KEY, model TEXT NOT NULL)",
    # Projects where the agent works without asking (Full Autonomy), and the folder this was switched on for.
    """
    CREATE TABLE IF NOT EXISTS local_autonomy (
        workspace_id TEXT PRIMARY KEY,
        root TEXT NOT NULL
    )
    """,
    # How the agent works in a project, if the user chose something else than Auto (local_workers.py).
    "CREATE TABLE IF NOT EXISTS local_execution (workspace_id TEXT PRIMARY KEY, mode TEXT NOT NULL)",
    # The brief that the workers of a chat hand on, and which of them is next. Kept until its task is done or the user asks for something else.
    """
    CREATE TABLE IF NOT EXISTS local_plans (
        conversation_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        root TEXT NOT NULL,
        plan TEXT NOT NULL
    )
    """,
    # Turns that did something without asking and have no saved answer yet. Until then their changes and git actions have the message id -id.
    """
    CREATE TABLE IF NOT EXISTS local_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        root TEXT NOT NULL,
        question TEXT NOT NULL,
        steps TEXT NOT NULL
    )
    """,
    # Saved logins (vault.py). The passwords are in the macOS Keychain.
    """
    CREATE TABLE IF NOT EXISTS local_logins (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        domain TEXT NOT NULL,
        label TEXT NOT NULL,
        username TEXT NOT NULL
    )
    """,
    # What the agent asked to do in the desktop's browser: sign in, fill in texts, or click something that acts. Never a user name or a password.
    """
    CREATE TABLE IF NOT EXISTS local_browser_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        conversation_id TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        details TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        result TEXT
    )
    """,
    # Connectors (mcp_client.py). secret_names: only the names; the secrets are in the macOS Keychain. tools: what it had when it was last tested, for the panel.
    """
    CREATE TABLE IF NOT EXISTS local_connectors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL, -- google, github or custom
        name TEXT NOT NULL,
        transport TEXT NOT NULL,
        command TEXT NOT NULL,
        url TEXT NOT NULL,
        secret_names TEXT NOT NULL DEFAULT '[]',
        tools TEXT NOT NULL DEFAULT '[]',
        enabled INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0 -- counts the changes; part of the names of its secrets
    )
    """,
    # Routines (local_routines.py). Times are UTC, as 2026-12-31T08:00:00Z. run_now: it is due, whatever its schedule says. workspace_id: the project whose folder it may read, or ''.
    """
    CREATE TABLE IF NOT EXISTS local_routines (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        prompt TEXT NOT NULL,
        schedule_type TEXT NOT NULL, -- cron or interval
        schedule_expr TEXT NOT NULL, -- five parts, or minutes
        timezone TEXT NOT NULL,
        workspace_id TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 1,
        run_now INTEGER NOT NULL DEFAULT 0,
        chat_id TEXT,
        last_run_at TEXT,
        next_run_at TEXT NOT NULL,
        last_status TEXT,
        last_summary TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS routine_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        routine_id INTEGER NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL, -- running, ok, needs_approval, failed or stopped
        summary TEXT NOT NULL DEFAULT '',
        chat_id TEXT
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
_CHANGES = "SELECT c.*, u.change_id AS undo_id FROM local_changes c LEFT JOIN local_undo u ON u.change_id = c.id"
_LAST_RUN = "SELECT COALESCE(MAX(ran), 0) FROM local_commands"


def _command(row) -> dict:
    return {**dict(row), "argv": json.loads(row["argv"]), "result": json.loads(row["result"]) if row["result"] else None}


def _git_action(row) -> dict:
    return {**dict(row), "details": json.loads(row["details"]), "result": json.loads(row["result"]) if row["result"] else None}


class LocalStore:
    def __init__(self, db):
        self.db = db
        with db.connect() as conn:
            db.begin_schema_change(conn)
            for table in _TABLES:
                db.create(conn, table)
            for table in ("local_changes", "local_git_actions"):
                db.add_column(conn, table, "auto", "INTEGER NOT NULL DEFAULT 0")  # 1: done with Full Autonomy, without a click
            db.add_column(conn, "local_logins", "auto_sign_in", "INTEGER NOT NULL DEFAULT 0")  # 1: the user lets the app sign in there without a click

    def get_folder(self, workspace_id: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT path FROM local_folders WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return row["path"] if row else None

    def set_folder(self, workspace_id: str, path: str | None) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_folders WHERE workspace_id = ?", (workspace_id,))
            if path:
                conn.execute("INSERT INTO local_folders (workspace_id, path) VALUES (?, ?)", (workspace_id, path))

    def get_sandbox(self, workspace_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT root, volume, fingerprint FROM local_sandboxes WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return dict(row) if row else None

    def owner(self) -> tuple[str, set[str]]:
        """(a name for this database, the volumes it knows)"""
        with self.db.connect() as conn:
            row = conn.execute("SELECT id FROM local_owner").fetchone()
            if not row:
                conn.execute("INSERT INTO local_owner (id) VALUES (?)", (uuid.uuid4().hex,))
                row = conn.execute("SELECT id FROM local_owner").fetchone()
            return row["id"], {r["volume"] for r in conn.execute("SELECT volume FROM local_sandboxes").fetchall()}

    def set_sandbox(self, workspace_id: str, sandbox: dict | None) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_sandboxes WHERE workspace_id = ?", (workspace_id,))
            if sandbox:
                conn.execute(
                    "INSERT INTO local_sandboxes (workspace_id, root, volume, fingerprint) VALUES (?, ?, ?, ?)",
                    (workspace_id, sandbox["root"], sandbox["volume"], sandbox["fingerprint"]),
                )

    @staticmethod
    def add_turn(
        conn, workspace_id: str, conversation_id: str, message_id: int, root: str,
        steps: list[dict], changes: list[Change], commands: list[Command] | tuple = (),
        git_actions: list[GitAction] | tuple = (), run: int | None = None,
    ) -> None:  # fmt: skip
        """Runs on the connection that saves the answer, so an answer is never saved without its changes. run: see begin_run()."""
        if run is not None:
            for table in ("local_changes", "local_git_actions"):
                conn.execute(f"UPDATE {table} SET message_id = ? WHERE message_id = ?", (message_id, -run))
            conn.execute("DELETE FROM local_runs WHERE id = ?", (run,))
        conn.execute(
            "INSERT INTO local_agent_steps (message_id, conversation_id, steps) VALUES (?, ?, ?)",
            (message_id, conversation_id, json.dumps(steps)),
        )
        for c in changes:
            LocalStore._insert_change(conn, workspace_id, conversation_id, message_id, root, c)

        ran = conn.execute(_LAST_RUN).fetchone()[0]
        for number, c in enumerate(commands, start=1):
            conn.execute(
                "INSERT INTO local_commands (workspace_id, conversation_id, message_id, root, argv, reason, seconds, with_changes, status, result, ran)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    workspace_id, conversation_id, message_id, root, json.dumps(c.argv), c.reason, c.seconds, int(c.with_changes),
                    "done" if c.result else "pending", json.dumps(c.result) if c.result else None, ran + number if c.result else None,
                ),
            )  # fmt: skip

        for a in git_actions:
            LocalStore._insert_git_action(conn, workspace_id, conversation_id, message_id, root, a)

    @staticmethod
    def add_steps(conn, conversation_id: str, message_id: int, steps: list[dict]) -> None:
        """For a turn without a folder: what the agent did in the browser. Runs on the connection that saves the answer."""
        conn.execute("INSERT INTO local_agent_steps (message_id, conversation_id, steps) VALUES (?, ?, ?)", (message_id, conversation_id, json.dumps(steps)))

    @staticmethod
    def add_browser_actions(conn, user_id: int, conversation_id: str, message_id: int, actions: list[dict]) -> None:
        for action in actions:
            conn.execute(
                "INSERT INTO local_browser_actions (user_id, conversation_id, message_id, kind, details) VALUES (?, ?, ?, ?, ?)",
                (user_id, conversation_id, message_id, action["kind"], json.dumps(action["details"])),
            )

    def list_browser_actions(self, conversation_id: str) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM local_browser_actions WHERE conversation_id = ? ORDER BY id", (conversation_id,)).fetchall()
        return [_git_action(row) for row in rows]

    def get_browser_action(self, user_id: int, action_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM local_browser_actions WHERE id = ? AND user_id = ?", (action_id, user_id)).fetchone()
        return _git_action(row) if row else None

    def settle_browser_action(self, action_id: int, status: str, result: dict | None = None) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE local_browser_actions SET status = ?, result = ? WHERE id = ? AND status = 'pending'",
                (status, json.dumps(result) if result else None, action_id),
            )

    def list_connectors(self, user_id: int) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM local_connectors WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
        return [{**dict(row), **{key: json.loads(row[key]) for key in ("command", "secret_names", "tools")}, "enabled": row["enabled"] == 1} for row in rows]

    def add_connector(self, user_id: int, kind: str, name: str, transport: str, command: list[str], url: str) -> int:
        """It is off."""
        with self.db.connect() as conn:
            return conn.execute(
                "INSERT INTO local_connectors (user_id, kind, name, transport, command, url) VALUES (?, ?, ?, ?, ?, ?) RETURNING id", (user_id, kind, name, transport, json.dumps(command), url)
            ).fetchall()[0]["id"]

    def change_connector(self, number: int, **changes) -> None:
        """changes: any of name, transport, command, url, secret_names, tools, enabled, revision."""
        columns = ("name", "transport", "command", "url", "secret_names", "tools", "enabled", "revision")
        values = {key: json.dumps(value) if isinstance(value, list) else int(value) if key == "enabled" else value for key, value in changes.items() if key in columns}
        with self.db.connect() as conn:
            conn.execute(f"UPDATE local_connectors SET {', '.join(f'{key} = ?' for key in values)} WHERE id = ?", (*values.values(), number))

    def delete_connector(self, number: int) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_connectors WHERE id = ?", (number,))

    @staticmethod
    def _routine(row) -> dict:
        return {**dict(row), "enabled": row["enabled"] == 1, "run_now": row["run_now"] == 1}

    def list_routines(self, user_id: int, runs: int = 10) -> list[dict]:
        """With the last runs of each, the newest first."""
        with self.db.connect() as conn:
            found = [self._routine(row) for row in conn.execute("SELECT * FROM local_routines WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()]
            for routine in found:
                routine["runs"] = [dict(row) for row in conn.execute("SELECT * FROM routine_runs WHERE routine_id = ? ORDER BY id DESC LIMIT ?", (routine["id"], runs)).fetchall()]
        return found

    def add_routine(self, user_id: int, name: str, prompt: str, schedule_type: str, schedule_expr: str, timezone: str, workspace_id: str, next_run_at: str) -> int:
        with self.db.connect() as conn:
            return conn.execute(
                "INSERT INTO local_routines (user_id, name, prompt, schedule_type, schedule_expr, timezone, workspace_id, next_run_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (user_id, name, prompt, schedule_type, schedule_expr, timezone, workspace_id, next_run_at),
            ).fetchall()[0]["id"]

    def change_routine(self, number: int, **changes) -> None:
        """changes: any of enabled, run_now, chat_id, next_run_at."""
        values = {key: int(value) if isinstance(value, bool) else value for key, value in changes.items() if key in ("enabled", "run_now", "chat_id", "next_run_at")}
        with self.db.connect() as conn:
            conn.execute(f"UPDATE local_routines SET {', '.join(f'{key} = ?' for key in values)} WHERE id = ?", (*values.values(), number))

    def delete_routine(self, number: int) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM routine_runs WHERE routine_id = ?", (number,))
            conn.execute("DELETE FROM local_routines WHERE id = ?", (number,))

    def due_routine(self, now: str) -> dict | None:
        """The one to run next: first what the user asked for just now."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM local_routines WHERE run_now = 1 OR (enabled = 1 AND next_run_at <= ?) ORDER BY run_now DESC, next_run_at, id LIMIT 1", (now,)).fetchone()
        return self._routine(row) if row else None

    def begin_routine_run(self, routine: dict, next_run_at: str, now: str) -> int | None:
        """The number of the new run, or None if the routine is not as it was read: then somebody else has begun it, paused it or deleted it."""
        with self.db.connect() as conn:
            taken = conn.execute(
                "UPDATE local_routines SET run_now = 0, next_run_at = ? WHERE id = ? AND run_now = ? AND enabled = ? AND next_run_at = ?",
                (next_run_at, routine["id"], int(routine["run_now"]), int(routine["enabled"]), routine["next_run_at"]),
            )
            if not taken.rowcount:
                return None
            return conn.execute("INSERT INTO routine_runs (routine_id, started_at, status) VALUES (?, ?, 'running') RETURNING id", (routine["id"], now)).fetchall()[0]["id"]

    def postpone_routine_run(self, routine: dict, run_id: int) -> None:
        """As if it had not begun: it is due again, unless it was paused meanwhile."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM routine_runs WHERE id = ?", (run_id,))
            conn.execute("UPDATE local_routines SET run_now = 1 WHERE id = ? AND enabled = ?", (routine["id"], int(routine["enabled"])))

    def finish_routine_run(self, number: int, run_id: int, status: str, summary: str, chat_id: str | None, now: str, keep: int = 50) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE routine_runs SET status = ?, summary = ?, chat_id = ?, finished_at = ? WHERE id = ?", (status, summary, chat_id, now, run_id))
            conn.execute("UPDATE local_routines SET last_run_at = ?, last_status = ?, last_summary = ? WHERE id = ?", (now, status, summary, number))
            conn.execute(
                "DELETE FROM routine_runs WHERE routine_id = ? AND id NOT IN (SELECT id FROM routine_runs WHERE routine_id = ? ORDER BY id DESC LIMIT ?)", (number, number, keep)
            )

    def end_interrupted_runs(self, now: str) -> None:
        """When the app starts: what still counts as running ended with the app."""
        summary = "Cortex Engine was closed while it ran."
        with self.db.connect() as conn:
            conn.execute("UPDATE local_routines SET last_run_at = ?, last_status = 'failed', last_summary = ? WHERE id IN (SELECT routine_id FROM routine_runs WHERE status = 'running')", (now, summary))
            conn.execute("UPDATE routine_runs SET status = 'failed', summary = ?, finished_at = ? WHERE status = 'running'", (summary, now))

    def list_logins(self, user_id: int) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id, domain, label, username, auto_sign_in FROM local_logins WHERE user_id = ? ORDER BY domain, label, id", (user_id,)).fetchall()
        return [{**dict(row), "auto_sign_in": row["auto_sign_in"] == 1} for row in rows]

    def add_login(self, user_id: int, domain: str, label: str, username: str) -> int:
        with self.db.connect() as conn:
            return conn.execute(
                "INSERT INTO local_logins (user_id, domain, label, username) VALUES (?, ?, ?, ?) RETURNING id", (user_id, domain, label, username)
            ).fetchall()[0]["id"]

    def change_login(self, login_id: int, domain: str, label: str, username: str) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE local_logins SET domain = ?, label = ?, username = ? WHERE id = ?", (domain, label, username, login_id))

    def set_auto_sign_in(self, login_id: int, on: bool) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE local_logins SET auto_sign_in = ? WHERE id = ?", (int(on), login_id))

    def delete_login(self, login_id: int) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_logins WHERE id = ?", (login_id,))

    @staticmethod
    def _insert_change(conn, workspace_id: str, conversation_id: str, message_id: int, root: str, c: Change, auto: int = 0) -> int:
        return conn.execute(
            "INSERT INTO local_changes (workspace_id, conversation_id, message_id, root, kind, path, old_text, new_text, reason, diff, auto)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (workspace_id, conversation_id, message_id, root, c.kind, c.path, c.old_text, c.new_text, c.reason, c.diff, auto),
        ).fetchall()[0]["id"]

    @staticmethod
    def _insert_git_action(conn, workspace_id: str, conversation_id: str, message_id: int, root: str, a: GitAction, auto: int = 0) -> int:
        return conn.execute(
            "INSERT INTO local_git_actions (workspace_id, conversation_id, message_id, root, kind, reason, details, auto)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (workspace_id, conversation_id, message_id, root, a.kind, a.reason, json.dumps(a.details), auto),
        ).fetchall()[0]["id"]

    # -- Full Autonomy (local_actions.py) ------------------------------------------------------
    def get_autonomy(self, workspace_id: str, root: str) -> bool:
        with self.db.connect() as conn:
            return conn.execute("SELECT 1 FROM local_autonomy WHERE workspace_id = ? AND root = ?", (workspace_id, root)).fetchone() is not None

    def set_autonomy(self, workspace_id: str, root: str | None = None) -> None:
        """root: the folder it is switched on for. None: off."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_autonomy WHERE workspace_id = ?", (workspace_id,))
            if root:
                conn.execute("INSERT INTO local_autonomy (workspace_id, root) VALUES (?, ?)", (workspace_id, root))

    def get_reviewer(self, workspace_id: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT model FROM local_reviewers WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return row["model"] if row else None

    def set_reviewer(self, workspace_id: str, model: str | None) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_reviewers WHERE workspace_id = ?", (workspace_id,))
            if model:
                conn.execute("INSERT INTO local_reviewers (workspace_id, model) VALUES (?, ?)", (workspace_id, model))

    def get_execution(self, workspace_id: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT mode FROM local_execution WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return row["mode"] if row else None

    def set_execution(self, workspace_id: str, mode: str) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_execution WHERE workspace_id = ?", (workspace_id,))
            conn.execute("INSERT INTO local_execution (workspace_id, mode) VALUES (?, ?)", (workspace_id, mode))

    def get_plan(self, conversation_id: str, root: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT plan FROM local_plans WHERE conversation_id = ? AND root = ?", (conversation_id, root)).fetchone()
        return json.loads(row["plan"]) if row else None

    def set_plan(self, workspace_id: str, conversation_id: str, root: str = "", plan: dict | None = None) -> None:
        """None forgets it."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_plans WHERE conversation_id = ?", (conversation_id,))
            if plan is not None:
                conn.execute("INSERT INTO local_plans (conversation_id, workspace_id, root, plan) VALUES (?, ?, ?, ?)", (conversation_id, workspace_id, root, json.dumps(plan)))

    def begin_run(self, workspace_id: str, conversation_id: str, root: str, question: str) -> int:
        with self.db.connect() as conn:
            return conn.execute(
                "INSERT INTO local_runs (workspace_id, conversation_id, root, question, steps) VALUES (?, ?, ?, ?, '[]') RETURNING id",
                (workspace_id, conversation_id, root, question),
            ).fetchall()[0]["id"]

    def save_run_steps(self, run: int, steps: list[dict]) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE local_runs SET steps = ? WHERE id = ?", (json.dumps(steps), run))

    def list_runs(self, conversation_id: str) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM local_runs WHERE conversation_id = ? ORDER BY id", (conversation_id,)).fetchall()
        return [{**dict(row), "steps": json.loads(row["steps"])} for row in rows]

    def add_change(self, workspace_id: str, conversation_id: str, message_id: int, root: str, change: Change) -> int:
        with self.db.connect() as conn:
            return self._insert_change(conn, workspace_id, conversation_id, message_id, root, change, auto=1)

    def drop_change(self, change_id: int) -> None:
        """Only one that was never written."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_changes WHERE id = ? AND status = 'pending'", (change_id,))

    def add_git_action(self, workspace_id: str, conversation_id: str, message_id: int, root: str, action: GitAction) -> int:
        with self.db.connect() as conn:
            return self._insert_git_action(conn, workspace_id, conversation_id, message_id, root, action, auto=1)

    def drop_git_action(self, action_id: int) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_git_actions WHERE id = ? AND status = 'pending'", (action_id,))

    def get_github(self, workspace_id: str, root: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT connection FROM local_github WHERE workspace_id = ? AND root = ?", (workspace_id, root)).fetchone()
        return json.loads(row["connection"]) if row else None

    def set_github(self, workspace_id: str, root: str = "", connection: dict | None = None) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_github WHERE workspace_id = ?", (workspace_id,))
            if connection:
                conn.execute("INSERT INTO local_github (workspace_id, root, connection) VALUES (?, ?, ?)", (workspace_id, root, json.dumps(connection)))

    def get_review(self, workspace_id: str, repo: str, base: str, head: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT result FROM local_pr_reviews WHERE workspace_id = ? AND repo = ? AND base = ? AND head = ?", (workspace_id, repo.casefold(), base, head)).fetchone()
        return json.loads(row["result"]) if row else None

    def save_review(self, workspace_id: str, repo: str, base: str, head: str, result: dict) -> None:
        """The first one counts."""
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO local_pr_reviews (workspace_id, repo, base, head, result) VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (workspace_id, repo.casefold(), base, head, json.dumps(result)),
            )

    def list_git_actions(self, conversation_id: str) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM local_git_actions WHERE conversation_id = ? ORDER BY id", (conversation_id,)).fetchall()
        return [_git_action(row) for row in rows]

    def get_git_action(self, workspace_id: str, action_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM local_git_actions WHERE id = ? AND workspace_id = ?", (action_id, workspace_id)).fetchone()
        return _git_action(row) if row else None

    def save_git_details(self, action_id: int, details: dict) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE local_git_actions SET details = ? WHERE id = ?", (json.dumps(details), action_id))

    def settle_git_action(self, action_id: int, status: str, result: dict | None = None) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE local_git_actions SET status = ?, result = ? WHERE id = ? AND status = 'pending'",
                (status, json.dumps(result) if result else None, action_id),
            )

    def list_commands(self, conversation_id: str) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM local_commands WHERE conversation_id = ? ORDER BY id", (conversation_id,)).fetchall()
        return [_command(row) for row in rows]

    def get_command(self, workspace_id: str, command_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM local_commands WHERE id = ? AND workspace_id = ?", (command_id, workspace_id)).fetchone()
        return _command(row) if row else None

    def settle_command(self, command_id: int, status: str, result: dict | None = None) -> None:
        with self.db.connect() as conn:
            ran = conn.execute(_LAST_RUN).fetchone()[0] + 1 if result else None
            conn.execute(
                "UPDATE local_commands SET status = ?, result = ?, ran = ? WHERE id = ? AND status = 'pending'",
                (status, json.dumps(result) if result else None, ran, command_id),
            )

    def list_allowed(self, workspace_id: str) -> list[list[str]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT argv FROM local_allowed_commands WHERE workspace_id = ? ORDER BY argv", (workspace_id,)).fetchall()
        return [json.loads(row["argv"]) for row in rows]

    def allow(self, workspace_id: str, argv: list[str]) -> None:
        self.disallow(workspace_id, argv)
        with self.db.connect() as conn:
            conn.execute("INSERT INTO local_allowed_commands (workspace_id, argv) VALUES (?, ?)", (workspace_id, json.dumps(argv)))

    def disallow(self, workspace_id: str, argv: list[str] | None = None) -> None:
        """Without argv: every command of the project."""
        with self.db.connect() as conn:
            if argv is None:
                conn.execute("DELETE FROM local_allowed_commands WHERE workspace_id = ?", (workspace_id,))
            else:
                conn.execute("DELETE FROM local_allowed_commands WHERE workspace_id = ? AND argv = ?", (workspace_id, json.dumps(argv)))

    def list_changes(self, conversation_id: str) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute(f"{_CHANGES} WHERE c.conversation_id = ? ORDER BY c.id", (conversation_id,)).fetchall()
        return [dict(row) for row in rows]

    def get_change(self, workspace_id: str, change_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(f"{_CHANGES} WHERE c.id = ? AND c.workspace_id = ?", (change_id, workspace_id)).fetchone()
        return dict(row) if row else None

    def save_undo(self, change_id: int, snapshot: Snapshot) -> None:
        """Call before the file is written. Committed at once, so a crash after the write can't lose the original."""
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO local_undo (change_id, before_text, after_hash, folders) VALUES (?, ?, ?, ?)",
                (change_id, snapshot.before, text_fingerprint(snapshot.after), json.dumps(snapshot.folders)),
            )

    def drop_undo(self, change_id: int) -> None:
        """Only when the file is known to be as it was before the change."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM local_undo WHERE change_id = ?", (change_id,))

    def get_undo(self, change_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT before_text, after_hash, folders FROM local_undo WHERE change_id = ?", (change_id,)).fetchone()
        return {"before": row["before_text"], "after": row["after_hash"], "folders": json.loads(row["folders"])} if row else None

    def later_change(self, change: dict) -> bool:
        """Whether a change applied after this one is still in the same file."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM local_changes c JOIN local_undo u ON u.change_id = c.id"
                " WHERE c.root = ? AND c.path = ? AND c.status = 'applied' AND u.id > (SELECT id FROM local_undo WHERE change_id = ?)",
                (change["root"], change["path"], change["id"]),
            ).fetchone()
        return row is not None

    def decide(self, change_id: int, status: str, act: Callable[[], None] = lambda: None, was: str = "pending") -> bool:
        """Move a change on from the status it was in, and run act. False if it had moved on already. If act fails, nothing changes."""
        with self.db.connect() as conn:
            # First, because it locks the row: of two clicks, or two tabs, only one gets to act.
            settled = conn.execute(
                "UPDATE local_changes SET status = ?, decided_at = ? WHERE id = ? AND status = ?",
                (status, utc_timestamp(), change_id, was),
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
            conn.execute("DELETE FROM local_undo WHERE change_id IN (SELECT id FROM local_changes WHERE conversation_id = ?)", (conversation_id,))
            for table in ("local_changes", "local_commands", "local_git_actions", "local_agent_steps", "local_runs", "local_browser_actions", "local_plans"):
                conn.execute(f"DELETE FROM {table} WHERE conversation_id = ?", (conversation_id,))
            # The routine stays, but not what it wrote into this chat.
            conn.execute("UPDATE routine_runs SET summary = '', chat_id = NULL WHERE chat_id = ?", (conversation_id,))
            conn.execute("UPDATE local_routines SET last_summary = '', chat_id = NULL WHERE chat_id = ?", (conversation_id,))

    @staticmethod
    def forget_workspace(conn, workspace_id: str) -> None:
        """Everything about a project. Runs on the connection that deletes the project itself, so that both happen or neither."""
        conn.execute("DELETE FROM local_undo WHERE change_id IN (SELECT id FROM local_changes WHERE workspace_id = ?)", (workspace_id,))
        # Before the chats are deleted: the steps only know their chat.
        for table in ("local_agent_steps", "local_browser_actions"):
            conn.execute(f"DELETE FROM {table} WHERE conversation_id IN (SELECT id FROM conversations WHERE workspace_id = ?)", (workspace_id,))
        conn.execute("DELETE FROM routine_runs WHERE routine_id IN (SELECT id FROM local_routines WHERE workspace_id = ?)", (workspace_id,))
        for table in (
            "local_folders", "local_changes", "local_sandboxes", "local_commands", "local_allowed_commands", "local_github", "local_git_actions",
            "local_pr_reviews", "local_reviewers", "local_autonomy", "local_runs", "local_execution", "local_plans", "local_routines",
        ):  # fmt: skip
            conn.execute(f"DELETE FROM {table} WHERE workspace_id = ?", (workspace_id,))
