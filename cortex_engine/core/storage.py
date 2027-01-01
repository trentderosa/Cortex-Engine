import uuid
import json
import re
import math
import hashlib
import hmac
import secrets
from pathlib import Path
from datetime import datetime, timedelta, timezone
from collections import Counter
from typing import Callable

from .database import TIMESTAMP_FORMAT, open_database, utc_timestamp
from .documents import Chunk, chunk_document
from .sources_only import CORRECTED_TITLE
from .workspace_memory import build_file_memory_item, is_quoted


def _tokenize_rank_text(text: str) -> list[str]:
    return re.findall(r"[a-zA-Z0-9']+", (text or "").lower())


def _rank_text_rows(query: str, rows: list[dict], text_getter, top_k: int = 5) -> list[dict]:
    query_tokens = set(_tokenize_rank_text(query))
    if not query_tokens or not rows:
        return []
    tokenized_rows = [Counter(_tokenize_rank_text(text_getter(row))) for row in rows]
    doc_freqs: Counter[str] = Counter()
    for token_counter in tokenized_rows:
        for token in token_counter:
            doc_freqs[token] += 1
    total_docs = len(rows)
    avgdl = sum(sum(counter.values()) for counter in tokenized_rows) / max(total_docs, 1)
    ranked: list[dict] = []
    for row, token_counter in zip(rows, tokenized_rows):
        dl = sum(token_counter.values())
        score = 0.0
        for token in query_tokens:
            freq = token_counter.get(token, 0)
            if not freq:
                continue
            df = doc_freqs.get(token, 0)
            idf = math.log((total_docs - df + 0.5) / (df + 0.5) + 1.0)
            numerator = freq * (1.5 + 1)
            denominator = freq + 1.5 * (1 - 0.75 + 0.75 * dl / max(avgdl, 1))
            score += idf * numerator / denominator
        if score > 0:
            enriched = dict(row)
            enriched["score"] = round(score, 4)
            ranked.append(enriched)
    ranked.sort(key=lambda row: (row.get("score", 0.0), row.get("importance", 0.0), row.get("id", 0)), reverse=True)
    return ranked[:top_k]


SESSION_DAYS = 30
_HASHED = re.compile(r"[0-9a-f]{64}")


def _hash_token(token: str) -> str:
    """What is stored of a session or a password reset. The token itself is random enough (at least 40 bytes) to need no salt and no slow hash."""
    return hashlib.sha256((token or "").encode("utf-8", "surrogatepass")).hexdigest()


def _add_guest_profile(account: dict, guest: dict) -> dict:
    """The account's memory plus what a guest chat learned. The account's own name and style win."""
    merged = {**guest, **{key: value for key, value in account.items() if value}}
    facts = [*(account.get("facts") or []), *(guest.get("facts") or [])]  # newest last: the oldest are dropped first
    merged["facts"] = list(dict.fromkeys(facts))
    return merged


def _workspace_row(row) -> dict:
    return {**dict(row), "sources_only": bool(row["sources_only"])}


class ChatStorage:
    """Accounts, sessions, chats, files and usage. With no arguments, uses the configured database.

    Queries are written in SQLite's dialect and also run on Postgres (see database.py), so avoid SQL that only one has.
    """

    def __init__(self, db_path: Path | None = None, database_url: str | None = None):
        self.db = open_database(db_path, database_url)
        self.db_path = getattr(self.db, "path", None)  # None on Postgres
        self._init_db()

    @staticmethod
    def _drop_plain_tokens(conn) -> None:
        """Until December 30, 2026 the tokens themselves were stored. Whoever has seen one, for example in a backup, must not get in with it,
        so these sessions and resets are ended and not converted. Their users sign in once more."""
        for table in ("user_sessions", "password_reset_tokens"):
            for (token,) in [tuple(row) for row in conn.execute(f"SELECT token FROM {table}").fetchall()]:
                if not _HASHED.fullmatch(token):
                    conn.execute(f"DELETE FROM {table} WHERE token = ?", (token,))

    def _connect(self):
        return self.db.connect()

    @staticmethod
    def _insert(conn, sql: str, params: tuple) -> int:
        """Run an INSERT and return the new row's id."""
        return int(conn.execute(f"{sql} RETURNING id", params).fetchall()[0][0])

    def _init_db(self) -> None:
        with self._connect() as conn:
            self.db.begin_schema_change(conn)
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS user_profiles (
                    conversation_id TEXT PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS uploaded_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    extracted_text TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    plan TEXT NOT NULL DEFAULT 'free',
                    stripe_customer_id TEXT,
                    stripe_subscription_id TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS user_sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    expires_at DATETIME NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS user_memory (
                    user_id INTEGER PRIMARY KEY,
                    profile_json TEXT NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS user_knowledge_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS password_reset_tokens (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    expires_at DATETIME NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS workspaces (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner_user_id INTEGER NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(owner_user_id) REFERENCES users(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS workspace_members (
                    workspace_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member',
                    joined_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (workspace_id, user_id),
                    FOREIGN KEY(workspace_id) REFERENCES workspaces(id),
                    FOREIGN KEY(user_id) REFERENCES users(id)
                )
                """
            )
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS workspace_memory_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    source_conversation_id TEXT,
                    source_message_id INTEGER,
                    memory_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    keywords_json TEXT NOT NULL DEFAULT '[]',
                    importance REAL NOT NULL DEFAULT 0.5,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(workspace_id) REFERENCES workspaces(id),
                    FOREIGN KEY(user_id) REFERENCES users(id),
                    FOREIGN KEY(source_conversation_id) REFERENCES conversations(id)
                )
                """
            )
            # Columns added after the first release.
            for table, column, definition in (
                ("user_knowledge_files", "workspace_id", "TEXT REFERENCES workspaces(id)"),  # NULL = personal file
                # Full length of the extracted text, which may be longer than what is stored (NULL = unknown).
                ("uploaded_files", "total_chars", "INTEGER"),
                ("user_knowledge_files", "total_chars", "INTEGER"),
                ("conversations", "user_id", "INTEGER"),
                ("conversations", "title", "TEXT"),
                ("conversations", "workspace_id", "TEXT REFERENCES workspaces(id)"),
                ("users", "stripe_customer_id", "TEXT"),
                ("users", "stripe_subscription_id", "TEXT"),
                ("messages", "citations", "TEXT"),
                ("messages", "sources_only", "INTEGER NOT NULL DEFAULT 0"),  # this answer was given in Sources-Only mode
                # Which model answered each prompt (NULL = recorded before this was tracked).
                ("usage_events", "provider", "TEXT"),
                ("usage_events", "model", "TEXT"),
                ("workspaces", "sources_only", "INTEGER NOT NULL DEFAULT 0"),
                ("workspaces", "instructions", "TEXT NOT NULL DEFAULT ''"),
            ):
                self.db.add_column(conn, table, column, definition)
            # Passages of uploaded files. The text itself stays in the file's own row.
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS document_chunks (
                    source TEXT NOT NULL, -- 'upload' = uploaded_files, 'knowledge' = user_knowledge_files
                    file_id INTEGER NOT NULL,
                    ordinal INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    start_char INTEGER NOT NULL,
                    end_char INTEGER NOT NULL,
                    terms TEXT NOT NULL,
                    PRIMARY KEY (source, file_id, ordinal)
                )
                """
            )
            # Signed-out prompts: a count per model, with nothing that identifies the sender.
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS anonymous_prompt_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT,
                    model TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._drop_plain_tokens(conn)
            for table in ("usage_events", "anonymous_prompt_events"):
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_created_at ON {table}(created_at)")

    def create_conversation(self, user_id: int | None = None, workspace_id: str | None = None) -> str:
        conversation_id = str(uuid.uuid4())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO conversations (id, user_id, workspace_id) VALUES (?, ?, ?)",
                (conversation_id, user_id, workspace_id),
            )
        return conversation_id

    def get_conversation_record(self, conversation_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, user_id, workspace_id, title, created_at
                FROM conversations
                WHERE id = ?
                """,
                (conversation_id,),
            ).fetchone()
        return dict(row) if row else None

    def conversation_exists(self, conversation_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
        return row is not None

    def conversation_owner(self, conversation_id: str) -> int | None:
        row = self.get_conversation_record(conversation_id)
        if not row:
            return None
        return row["user_id"]

    def conversation_workspace(self, conversation_id: str) -> str | None:
        row = self.get_conversation_record(conversation_id)
        if not row:
            return None
        return row.get("workspace_id")

    def _add_message(
        self, conn, conversation_id: str, role: str, content: str, citations: list[dict] | None = None, sources_only: bool = False
    ) -> int:
        return self._insert(
            conn,
            "INSERT INTO messages (conversation_id, role, content, citations, sources_only) VALUES (?, ?, ?, ?, ?)",
            (conversation_id, role, content, json.dumps(citations) if citations else None, int(sources_only)),
        )

    def add_message(self, conversation_id: str, role: str, content: str, citations: list[dict] | None = None) -> int:
        with self._connect() as conn:
            return self._add_message(conn, conversation_id, role, content, citations)

    def add_turn(
        self,
        conversation_id: str,
        question: str,
        answer: str,
        citations: list[dict] | None = None,
        sources_only: bool = False,
        also: Callable | None = None,
    ) -> tuple[int, int]:
        """Save a question and its answer together, or neither. Returns both message ids.

        also(conn, answer's id) saves whatever else belongs to the turn, in the same transaction.
        """
        with self._connect() as conn:
            if not conn.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)).fetchone():
                raise LookupError("The chat was deleted while it was being answered.")  # SQLite would keep the messages of a deleted chat
            question_id = self._add_message(conn, conversation_id, "user", question)
            answer_id = self._add_message(conn, conversation_id, "assistant", answer, citations, sources_only)
            if also:
                also(conn, answer_id)
            return question_id, answer_id

    def get_cited_messages(self, conversation_id: str) -> list[dict]:
        """Messages for display, with ids and citations. get_messages() is what goes to the model."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, role, content, citations, sources_only FROM messages WHERE conversation_id = ? ORDER BY id", (conversation_id,)
            ).fetchall()
        return [
            {**dict(row), "citations": json.loads(row["citations"] or "[]"), "sources_only": bool(row["sources_only"])} for row in rows
        ]

    def get_message_citations(self, conversation_id: str, message_id: int | None = None) -> list[dict]:
        """Citations of one message, or of the latest answer when no id is given."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT citations FROM messages WHERE conversation_id = ? AND role = 'assistant' AND id = COALESCE(?, id)"
                " ORDER BY id DESC LIMIT 1",
                (conversation_id, message_id),
            ).fetchone()
        return json.loads(row["citations"] or "[]") if row else []

    def get_messages(self, conversation_id: str, limit: int | None = None) -> list[dict]:
        query = """
            SELECT role, content
            FROM messages
            WHERE conversation_id = ?
            ORDER BY id ASC
        """
        params: list = [conversation_id]
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [{"role": row["role"], "content": row["content"]} for row in rows]

    def claim_anonymous_conversation(self, conversation_id: str, user_id: int) -> bool:
        """Link a guest chat to a user after login, and move what it learned to the account. Both happen, or neither."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT user_id FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if not row:
                return False
            if row["user_id"] is not None:
                return False  # Already owned; don't override.
            cur = conn.execute(
                "UPDATE conversations SET user_id = ? WHERE id = ? AND user_id IS NULL",
                (user_id, conversation_id),
            )
            if not cur.rowcount:
                return False
            guest = self._read_profile(conn, "user_profiles", "conversation_id", conversation_id)
            if guest:
                account = self._read_profile(conn, "user_memory", "user_id", user_id)
                self._write_profile(conn, "user_memory", "user_id", user_id, _add_guest_profile(account, guest))
                conn.execute("DELETE FROM user_profiles WHERE conversation_id = ?", (conversation_id,))
            return True

    def claim_anonymous_conversations(self, conversation_ids: list[str], user_id: int) -> list[str]:
        """Claim multiple anonymous conversations from the same browser after login."""
        claimed: list[str] = []
        for conversation_id in conversation_ids:
            normalized = (conversation_id or "").strip()
            if not normalized:
                continue
            if self.claim_anonymous_conversation(normalized, user_id):
                claimed.append(normalized)
        return claimed

    def list_conversations(
        self,
        limit: int = 30,
        user_id: int | None = None,
        workspace_id: str | None = None,
        include_conversation_ids: list[str] | None = None,
        general_only: bool = False,
    ) -> list[dict]:
        """Newest first, project chats included unless a project or general_only is given."""
        query = """
            SELECT
                c.id AS conversation_id,
                c.title AS title,
                c.workspace_id AS workspace_id,
                c.user_id AS user_id,
                c.created_at AS created_at,
                (
                    SELECT MAX(m2.created_at)
                    FROM messages m2
                    WHERE m2.conversation_id = c.id
                ) AS last_message_at
            FROM conversations c
            {where_clause}
            ORDER BY
                COALESCE((SELECT MAX(m3.created_at) FROM messages m3 WHERE m3.conversation_id = c.id), c.created_at) DESC,
                COALESCE((SELECT MAX(m4.id) FROM messages m4 WHERE m4.conversation_id = c.id), 0) DESC
            LIMIT ?
        """
        clauses: list[str] = []
        params: list[object] = []
        if user_id is not None and include_conversation_ids:
            placeholders = ",".join("?" * len(include_conversation_ids))
            clauses.append(f"(c.user_id = ? OR (c.user_id IS NULL AND c.id IN ({placeholders})))")
            params.append(user_id)
            params.extend(include_conversation_ids)
        elif user_id is not None:
            clauses.append("c.user_id = ?")
            params.append(user_id)
        if workspace_id is not None:
            clauses.append("c.workspace_id = ?")
            params.append(workspace_id)
        elif general_only:
            clauses.append("c.workspace_id IS NULL")
        where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = query.format(where_clause=where_clause)
        with self._connect() as conn:
            params.append(limit)
            rows = conn.execute(query, tuple(params)).fetchall()
            items: list[dict] = []
            for row in rows:
                preview = self._build_conversation_preview(conn, row["conversation_id"])
                items.append(
                    {
                        "conversation_id": row["conversation_id"],
                        "title": row["title"],
                        "workspace_id": row["workspace_id"],
                        "user_id": row["user_id"],
                        "created_at": row["created_at"],
                        "last_message_at": row["last_message_at"],
                        "preview": preview,
                    }
                )
            return items

    def _build_conversation_preview(self, conn, conversation_id: str) -> str:
        rows = conn.execute(
            """
            SELECT role, content
            FROM messages
            WHERE conversation_id = ?
            ORDER BY id DESC
            LIMIT 10
            """,
            (conversation_id,),
        ).fetchall()
        if not rows:
            return "New conversation"

        recent = [{"role": row["role"], "content": row["content"]} for row in reversed(rows)]
        user_messages = [m["content"] for m in recent if m["role"] == "user"]
        assistant_messages = [m["content"] for m in recent if m["role"] == "assistant"]

        latest_user = self._clean_preview_text(user_messages[-1]) if user_messages else ""
        latest_assistant = self._clean_preview_text(assistant_messages[-1]) if assistant_messages else ""

        # Use multiple turns to generate a compact summary-style title.
        if latest_user and latest_assistant:
            summary = f"{latest_user} -> {latest_assistant}"
        else:
            summary = latest_user or latest_assistant or "New conversation"
        return summary[:90]

    def _clean_preview_text(self, text: str) -> str:
        cleaned = (text or "").strip()
        if not cleaned:
            return ""
        cleaned = re.sub(r"\s+", " ", cleaned)
        cleaned = re.sub(r"[*_`#>\[\]\(\)]+", "", cleaned)
        if len(cleaned) > 45:
            cleaned = cleaned[:45].rstrip() + "..."
        return cleaned

    @staticmethod
    def _read_profile(conn, table: str, key: str, value) -> dict:
        row = conn.execute(f"SELECT profile_json FROM {table} WHERE {key} = ?", (value,)).fetchone()
        try:
            return json.loads(row["profile_json"]) if row else {}
        except ValueError:
            return {}

    @staticmethod
    def _write_profile(conn, table: str, key: str, value, profile: dict) -> None:
        conn.execute(
            f"""
            INSERT INTO {table} ({key}, profile_json) VALUES (?, ?)
            ON CONFLICT({key}) DO UPDATE SET profile_json = excluded.profile_json, updated_at = excluded.updated_at
            """,
            (value, json.dumps(profile, ensure_ascii=True)),
        )

    def get_user_profile(self, conversation_id: str) -> dict:
        """What a guest chat has learned about the person."""
        with self._connect() as conn:
            return self._read_profile(conn, "user_profiles", "conversation_id", conversation_id)

    def upsert_user_profile(self, conversation_id: str, profile: dict) -> None:
        with self._connect() as conn:
            self._write_profile(conn, "user_profiles", "conversation_id", conversation_id, profile)

    def add_uploaded_file(
        self,
        conversation_id: str,
        filename: str,
        media_type: str,
        extracted_text: str,
        total_chars: int | None = None,
    ) -> int:
        with self._connect() as conn:
            file_id = self._insert(
                conn,
                """
                INSERT INTO uploaded_files (conversation_id, filename, media_type, extracted_text, total_chars)
                VALUES (?, ?, ?, ?, ?)
                """,
                (conversation_id, filename, media_type, extracted_text, total_chars),
            )
            self._index_document(conn, "upload", file_id, filename, media_type, extracted_text)
            return file_id

    _FILE_TABLES = {"upload": ("uploaded_files", "extracted_text"), "knowledge": ("user_knowledge_files", "content")}

    def _index_document(
        self, conn, source: str, file_id: int, filename: str, media_type: str, text: str
    ) -> list[Chunk]:
        chunks = chunk_document(filename, media_type, text)
        # DO NOTHING: two questions can index the same older file at once.
        conn.executemany(
            "INSERT INTO document_chunks (source, file_id, ordinal, kind, number, start_char, end_char, terms)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            [(source, file_id, c.ordinal, c.kind, c.number, c.start, c.end, c.terms) for c in chunks],
        )
        return chunks

    def get_document_text(self, source: str, file_id: int) -> str | None:
        table, column = self._FILE_TABLES[source]
        with self._connect() as conn:
            row = conn.execute(f"SELECT {column} FROM {table} WHERE id = ?", (file_id,)).fetchone()
        return row[0] if row else None

    def get_document_chunks(self, source: str, file_id: int) -> list[Chunk]:
        """The file's passages. Files uploaded before passages existed are indexed the first time they are needed."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ordinal, kind, number, start_char, end_char, terms FROM document_chunks"
                " WHERE source = ? AND file_id = ? ORDER BY ordinal",
                (source, file_id),
            ).fetchall()
            if rows:
                return [Chunk(*row) for row in rows]
            table, column = self._FILE_TABLES[source]
            media_type = "media_type" if source == "upload" else "''"
            row = conn.execute(f"SELECT filename, {media_type}, {column} FROM {table} WHERE id = ?", (file_id,)).fetchone()
            return self._index_document(conn, source, file_id, *row) if row else []

    def list_attached_documents(self, conversation_id: str) -> list[dict]:
        """Every file of a chat, newest first, without its text."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, filename, length(extracted_text) AS stored_chars, total_chars FROM uploaded_files"
                " WHERE conversation_id = ? ORDER BY id DESC",
                (conversation_id,),
            ).fetchall()
        return [{"source": "upload", **dict(row)} for row in rows]

    def list_project_documents(self, workspace_id: str, exclude_conversation_id: str, limit: int) -> list[dict]:
        """A project's files and the attachments of its other chats, newest first, without their text."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT 'knowledge' AS source, id, filename, length(content) AS stored_chars, total_chars, created_at
                FROM user_knowledge_files WHERE workspace_id = ?
                UNION ALL
                SELECT 'upload', f.id, f.filename, length(f.extracted_text), f.total_chars, f.created_at
                FROM uploaded_files f JOIN conversations c ON c.id = f.conversation_id
                WHERE c.workspace_id = ? AND c.id != ?
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (workspace_id, workspace_id, exclude_conversation_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_personal_documents(self, user_id: int, limit: int) -> list[dict]:
        """A user's own notes (not project files), newest first, without their text."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, filename, length(content) AS stored_chars, total_chars FROM user_knowledge_files"
                " WHERE user_id = ? AND workspace_id IS NULL ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [{"source": "knowledge", **dict(row)} for row in rows]

    def can_read_document(self, source: str, file_id: int, conversation_id: str, user_id: int | None) -> bool:
        """Whether someone who may open this chat may also open this file."""
        with self._connect() as conn:
            chat = conn.execute("SELECT workspace_id FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
            if not chat:
                return False
            if source == "upload":
                row = conn.execute(
                    "SELECT c.id AS chat, c.workspace_id FROM uploaded_files f JOIN conversations c ON c.id = f.conversation_id"
                    " WHERE f.id = ?",
                    (file_id,),
                ).fetchone()
                if row and row["chat"] == conversation_id:
                    return True
            else:
                row = conn.execute("SELECT user_id, workspace_id FROM user_knowledge_files WHERE id = ?", (file_id,)).fetchone()
                if row and row["workspace_id"] is None:
                    return user_id is not None and row["user_id"] == user_id  # a personal note, even if cited in a shared chat
        return bool(row and row["workspace_id"] and row["workspace_id"] == chat["workspace_id"])

    def _hash_password(self, password: str, salt: str | None = None) -> str:
        chosen_salt = salt or secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            chosen_salt.encode("utf-8"),
            120_000,
        )
        return f"{chosen_salt}${digest.hex()}"

    def _verify_password(self, password: str, encoded: str) -> bool:
        try:
            salt, expected = encoded.split("$", 1)
        except ValueError:
            return False
        actual = self._hash_password(password, salt=salt).split("$", 1)[1]
        return hmac.compare_digest(actual, expected)

    def create_user(self, email: str, password: str) -> dict:
        normalized = email.strip().lower()
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        plan = "free"
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT id FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if exists:
                raise ValueError("Email is already registered.")
            password_hash = self._hash_password(password)
            conn.execute(
                "INSERT INTO users (email, password_hash, plan) VALUES (?, ?, ?) ON CONFLICT (email) DO NOTHING",
                (normalized, password_hash, plan),
            )
            row = conn.execute(
                "SELECT id, email, plan, stripe_customer_id, stripe_subscription_id, created_at, password_hash"
                " FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if row["password_hash"] != password_hash:  # hashes are salted: someone registered this email just before us
                raise ValueError("Email is already registered.")
        return {key: value for key, value in dict(row).items() if key != "password_hash"}

    def upsert_creator_user(self, email: str, password: str) -> dict:
        """Create or update the creator account, always setting plan to 'creator'."""
        normalized = email.strip().lower()
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        password_hash = self._hash_password(password)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, password_hash FROM users WHERE email = ?", (normalized,)
            ).fetchone()
            if existing:
                if not self._verify_password(password, existing["password_hash"]):
                    # Emails are not verified at sign-up, so someone else may have registered this one
                    # first. Taking it over must also end their sessions.
                    conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (int(existing["id"]),))
                    conn.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (int(existing["id"]),))
                conn.execute(
                    "UPDATE users SET password_hash = ?, plan = 'creator' WHERE email = ?",
                    (password_hash, normalized),
                )
                user_id = int(existing["id"])
            else:
                user_id = self._insert(
                    conn,
                    "INSERT INTO users (email, password_hash, plan) VALUES (?, ?, 'creator')",
                    (normalized, password_hash),
                )
            row = conn.execute(
                "SELECT id, email, plan, stripe_customer_id, stripe_subscription_id, created_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return dict(row)

    def sync_creator_plan(self, email: str) -> dict | None:
        normalized = (email or "").strip().lower()
        if not normalized:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE users SET plan = 'creator' WHERE email = ?",
                (normalized,),
            )
            refreshed = conn.execute(
                "SELECT id, email, plan, stripe_customer_id, stripe_subscription_id, created_at FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
        return dict(refreshed) if refreshed else None

    def authenticate_user_detailed(self, email: str, password: str) -> tuple[dict | None, str]:
        normalized = email.strip().lower()
        if not normalized:
            return None, "missing_email"
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, email, password_hash, plan, stripe_customer_id, stripe_subscription_id, created_at FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
        if not row:
            return None, "account_not_found"
        if not self._verify_password(password, row["password_hash"]):
            return None, "password_mismatch"
        return (
            {
                "id": row["id"],
                "email": row["email"],
                "plan": row["plan"],
                "stripe_customer_id": row["stripe_customer_id"],
                "stripe_subscription_id": row["stripe_subscription_id"],
                "created_at": row["created_at"],
            },
            "ok",
        )

    def authenticate_user(self, email: str, password: str) -> dict | None:
        user, _reason = self.authenticate_user_detailed(email=email, password=password)
        return user

    def change_password(self, user_id: int, current_password: str, new_password: str) -> bool:
        if len(new_password or "") < 8:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT password_hash FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                return False
            if not self._verify_password(current_password, row["password_hash"]):
                return False
            new_hash = self._hash_password(new_password)
            cur = conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (new_hash, user_id),
            )
            # Whoever else is signed in may be the reason for the new password.
            conn.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            return cur.rowcount > 0

    def create_password_reset_token(self, email: str, ttl_minutes: int = 30) -> str | None:
        normalized = (email or "").strip().lower()
        if not normalized:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if not row:
                return None
            user_id = int(row["id"])
            token = secrets.token_urlsafe(40)
            expires_at = utc_timestamp(timedelta(minutes=max(ttl_minutes, 5)))
            conn.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (user_id,))
            conn.execute(
                "INSERT INTO password_reset_tokens (token, user_id, expires_at) VALUES (?, ?, ?)",
                (_hash_token(token), user_id, expires_at),
            )
            return token

    def reset_password_with_token(self, token: str, new_password: str) -> bool:
        if len(new_password or "") < 8:
            return False
        now = utc_timestamp()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT user_id
                FROM password_reset_tokens
                WHERE token = ? AND expires_at > ?
                """,
                (_hash_token((token or "").strip()), now),
            ).fetchone()
            if not row:
                return False
            user_id = int(row["user_id"])
            new_hash = self._hash_password(new_password)
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))
            conn.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            return True

    def reset_password_by_email(self, email: str, new_password: str) -> bool:
        normalized = (email or "").strip().lower()
        if not normalized or len(new_password or "") < 8:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if not row:
                return False
            user_id = int(row["id"])
            new_hash = self._hash_password(new_password)
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))
            conn.execute("DELETE FROM password_reset_tokens WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            return True

    def create_session(self, user_id: int, ttl_days: int = SESSION_DAYS) -> str:
        token = secrets.token_urlsafe(48)
        expires_at = utc_timestamp(timedelta(days=max(ttl_days, 1)))
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO user_sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
                (_hash_token(token), user_id, expires_at),
            )
        return token

    def get_user_by_token(self, token: str, max_age_days: int | None = None) -> dict | None:
        now = utc_timestamp()
        age_clause = ""
        params: list[object] = [_hash_token(token), now]
        if max_age_days is not None:
            age_clause = " AND s.created_at >= ?"
            params.append(utc_timestamp(-timedelta(days=max(max_age_days, 1))))
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT u.id, u.email, u.plan, u.created_at, s.expires_at
                       ,u.stripe_customer_id, u.stripe_subscription_id, s.created_at AS session_created_at
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = ? AND s.expires_at > ?
                {age_clause}
                """,
                tuple(params),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "email": row["email"],
            "plan": row["plan"],
            "stripe_customer_id": row["stripe_customer_id"],
            "stripe_subscription_id": row["stripe_subscription_id"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
        }

    def get_user_by_id(self, user_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, email, plan, stripe_customer_id, stripe_subscription_id, created_at
                FROM users
                WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
        if not row:
            return None
        return dict(row)

    def delete_session(self, token: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM user_sessions WHERE token = ?", (_hash_token(token),))

    def delete_sessions_for_user(self, user_id: int) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            return int(cur.rowcount or 0)

    def touch_session(self, token: str, ttl_days: int = SESSION_DAYS) -> bool:
        new_expiry = utc_timestamp(timedelta(days=max(ttl_days, 1)))
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE user_sessions
                SET expires_at = ?
                WHERE token = ? AND expires_at > ?
                """,
                (new_expiry, _hash_token(token), utc_timestamp()),
            )
            return cur.rowcount > 0

    def record_usage_event(
        self,
        user_id: int,
        event_type: str = "chat_input",
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO usage_events (user_id, event_type, provider, model) VALUES (?, ?, ?, ?)",
                (user_id, event_type, provider, model),
            )

    def record_anonymous_prompt(self, provider: str | None = None, model: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO anonymous_prompt_events (provider, model) VALUES (?, ?)",
                (provider, model),
            )

    def usage_count_last_hour(self, user_id: int, event_type: str = "chat_input") -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(1) AS cnt
                FROM usage_events
                WHERE user_id = ?
                  AND event_type = ?
                  AND created_at >= ?
                """,
                (user_id, event_type, utc_timestamp(-timedelta(hours=1))),
            ).fetchone()
        return int(row["cnt"] if row else 0)

    def get_user_memory(self, user_id: int) -> dict:
        with self._connect() as conn:
            return self._read_profile(conn, "user_memory", "user_id", user_id)

    def upsert_user_memory(self, user_id: int, profile: dict) -> None:
        with self._connect() as conn:
            self._write_profile(conn, "user_memory", "user_id", user_id, profile)

    def set_user_plan_by_email(self, email: str, plan: str) -> bool:
        normalized = (email or "").strip().lower()
        if not normalized:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET plan = ? WHERE email = ?",
                (plan, normalized),
            )
            return cur.rowcount > 0

    def set_user_plan_by_id(self, user_id: int, plan: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET plan = ? WHERE id = ?",
                (plan, user_id),
            )
            return cur.rowcount > 0

    def set_user_plan_by_stripe_customer(self, stripe_customer_id: str, plan: str) -> bool:
        customer = (stripe_customer_id or "").strip()
        if not customer:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET plan = ? WHERE stripe_customer_id = ?",
                (plan, customer),
            )
            return cur.rowcount > 0

    def set_user_billing_ids(
        self,
        user_id: int,
        stripe_customer_id: str | None = None,
        stripe_subscription_id: str | None = None,
    ) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE users
                SET stripe_customer_id = COALESCE(?, stripe_customer_id),
                    stripe_subscription_id = COALESCE(?, stripe_subscription_id)
                WHERE id = ?
                """,
                (stripe_customer_id, stripe_subscription_id, user_id),
            )
            return cur.rowcount > 0

    def set_subscription_by_stripe_customer(
        self,
        stripe_customer_id: str,
        stripe_subscription_id: str,
    ) -> bool:
        customer = (stripe_customer_id or "").strip()
        subscription = (stripe_subscription_id or "").strip()
        if not customer or not subscription:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET stripe_subscription_id = ? WHERE stripe_customer_id = ?",
                (subscription, customer),
            )
            return cur.rowcount > 0

    def admin_stats(self) -> dict:
        with self._connect() as conn:
            users_total = conn.execute("SELECT COUNT(1) AS cnt FROM users").fetchone()["cnt"]
            conversations_total = conn.execute("SELECT COUNT(1) AS cnt FROM conversations").fetchone()["cnt"]
            messages_total = conn.execute("SELECT COUNT(1) AS cnt FROM messages").fetchone()["cnt"]
            active_last_24h = conn.execute(
                """
                SELECT COUNT(DISTINCT user_id) AS cnt
                FROM usage_events
                WHERE created_at >= ?
                """,
                (utc_timestamp(-timedelta(hours=24)),),
            ).fetchone()["cnt"]
            plan_rows = conn.execute(
                "SELECT plan, COUNT(1) AS cnt FROM users GROUP BY plan ORDER BY plan ASC"
            ).fetchall()
            plans = {row["plan"]: int(row["cnt"]) for row in plan_rows}
        return {
            "users_total": int(users_total or 0),
            "conversations_total": int(conversations_total or 0),
            "messages_total": int(messages_total or 0),
            "active_users_last_24h": int(active_last_24h or 0),
            "plans": plans,
        }

    def admin_metrics(self, creator_email: str = "", signup_limit: int = 25) -> dict:
        """Usage totals for the creator dashboard.

        Counts and account metadata only. Never select message, title, memory or file columns here.
        Windows are rolling: the last 24 hours, 7 days and 30 days.
        """
        now = datetime.now(timezone.utc)
        cutoffs = tuple((now - timedelta(days=days)).strftime(TIMESTAMP_FORMAT) for days in (1, 7, 30))
        windows = ("today", "7d", "30d")
        creator_email = (creator_email or "").strip().lower()

        def counts(row) -> dict:
            return {name: int(row[index] or 0) for index, name in enumerate(windows)}

        def plan_of(row) -> str:
            if creator_email and row["email"] == creator_email:
                return "creator"
            plan = (row["plan"] or "").strip().lower()
            return plan if plan in ("pro5", "pro10", "creator") else "free"

        in_windows = ", ".join(["COUNT(CASE WHEN created_at >= ? THEN 1 END)"] * 3)
        with self._connect() as conn:
            self.db.begin_snapshot(conn)  # one snapshot, so the totals agree with each other
            users = conn.execute("SELECT email, plan, created_at FROM users ORDER BY created_at DESC, id DESC").fetchall()
            new_users = counts(conn.execute(f"SELECT {in_windows} FROM users", cutoffs).fetchone())
            active = conn.execute(
                """
                SELECT COUNT(DISTINCT CASE WHEN created_at >= ? THEN user_id END),
                       COUNT(DISTINCT CASE WHEN created_at >= ? THEN user_id END),
                       COUNT(DISTINCT user_id)
                FROM usage_events
                WHERE event_type = 'chat_input' AND created_at >= ?
                """,
                cutoffs,
            ).fetchone()
            anonymous = counts(conn.execute(f"SELECT {in_windows} FROM anonymous_prompt_events", cutoffs).fetchone())
            model_rows = conn.execute(
                f"""
                SELECT {in_windows}, provider, model
                FROM (
                    SELECT provider, model, created_at FROM usage_events WHERE event_type = 'chat_input'
                    UNION ALL
                    SELECT provider, model, created_at FROM anonymous_prompt_events
                ) AS prompts
                WHERE created_at >= ?
                GROUP BY provider, model
                ORDER BY 3 DESC, COALESCE(provider, ''), COALESCE(model, '')
                """,
                (*cutoffs, cutoffs[-1]),
            ).fetchall()

        by_model = [{"provider": row["provider"], "model": row["model"], **counts(row)} for row in model_rows]
        by_plan = {"free": 0, "pro5": 0, "pro10": 0, "creator": 0}
        for row in users:
            by_plan[plan_of(row)] += 1
        return {
            "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "users": {
                "total": len(users),
                "new": new_users,
                "recent_signups": [
                    {"email": row["email"], "plan": plan_of(row), "created_at": row["created_at"]}
                    for row in users[:signup_limit]
                ],
            },
            "active_users": {"dau": active[0], "wau": active[1], "mau": active[2]},
            "prompts": {
                **{name: sum(row[name] for row in by_model) for name in windows},
                "anonymous": anonymous,
                "by_model": by_model,
            },
            "plans": {
                "by_plan": by_plan,
                "free": by_plan["free"],
                "paid": by_plan["pro5"] + by_plan["pro10"],
                "creator": by_plan["creator"],
            },
        }

    def set_conversation_title(self, conversation_id: str, title: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE conversations SET title = ? WHERE id = ?",
                ((title or "")[:80], conversation_id),
            )

    def delete_conversation(self, conversation_id: str, user_id: int | None = None) -> bool:
        with self._connect() as conn:
            if user_id is not None:
                row = conn.execute(
                    "SELECT user_id FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()
                if not row or row["user_id"] != user_id:
                    return False
            conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
            conn.execute("DELETE FROM user_profiles WHERE conversation_id = ?", (conversation_id,))
            conn.execute(
                "DELETE FROM document_chunks WHERE source = 'upload'"
                " AND file_id IN (SELECT id FROM uploaded_files WHERE conversation_id = ?)",
                (conversation_id,),
            )
            conn.execute("DELETE FROM uploaded_files WHERE conversation_id = ?", (conversation_id,))
            # What was learned in a project chat outlives it, but not the excerpts of the files deleted with it.
            conn.execute(
                "DELETE FROM workspace_memory_items WHERE source_conversation_id = ? AND memory_type = 'file'",
                (conversation_id,),
            )
            result = conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            return result.rowcount > 0

    def add_user_knowledge_file(
        self,
        user_id: int,
        filename: str,
        content: str,
        workspace_id: str | None = None,
        total_chars: int | None = None,
    ) -> int:
        with self._connect() as conn:
            file_id = self._insert(
                conn,
                "INSERT INTO user_knowledge_files (user_id, filename, content, workspace_id, total_chars) VALUES (?, ?, ?, ?, ?)",
                (user_id, filename, content, workspace_id, total_chars),
            )
            self._index_document(conn, "knowledge", file_id, filename, "", content)
            return file_id

    def list_user_knowledge_files(self, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, filename, created_at, workspace_id FROM user_knowledge_files WHERE user_id = ? ORDER BY id DESC LIMIT 20",
                (user_id,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "filename": row["filename"],
                "created_at": row["created_at"],
                "workspace_id": row["workspace_id"],
            }
            for row in rows
        ]

    def delete_user_knowledge_file(self, file_id: int, user_id: int) -> bool:
        with self._connect() as conn:
            file = conn.execute(
                "SELECT filename, content, workspace_id FROM user_knowledge_files WHERE id = ? AND user_id = ?",
                (file_id, user_id),
            ).fetchone()
            if not file:
                return False
            conn.execute("DELETE FROM user_knowledge_files WHERE id = ?", (file_id,))
            conn.execute("DELETE FROM document_chunks WHERE source = 'knowledge' AND file_id = ?", (file_id,))
            if file["workspace_id"]:
                # The project remembers an excerpt. One row only: the same file may have been added twice.
                conn.execute(
                    """
                    DELETE FROM workspace_memory_items WHERE id = (
                        SELECT MIN(id) FROM workspace_memory_items
                        WHERE workspace_id = ? AND memory_type = 'file' AND source_conversation_id IS NULL AND content = ?
                    )
                    """,
                    (file["workspace_id"], build_file_memory_item(file["filename"], file["content"])["content"]),
                )
            return True

    # ------------------------------------------------------------------
    # Workspaces
    # ------------------------------------------------------------------

    def get_user_by_email(self, email: str) -> dict | None:
        normalized = (email or "").strip().lower()
        if not normalized:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, email, plan, created_at FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
        return dict(row) if row else None

    def create_workspace(self, name: str, owner_user_id: int) -> dict:
        workspace_id = str(uuid.uuid4())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO workspaces (id, name, owner_user_id) VALUES (?, ?, ?)",
                (workspace_id, (name or "").strip(), owner_user_id),
            )
            conn.execute(
                "INSERT INTO workspace_members (workspace_id, user_id, role) VALUES (?, ?, 'owner')",
                (workspace_id, owner_user_id),
            )
            row = conn.execute(
                "SELECT id, name, owner_user_id, created_at, sources_only, instructions FROM workspaces WHERE id = ?",
                (workspace_id,),
            ).fetchone()
        workspace = _workspace_row(row)
        workspace["conversation_count"] = 0
        workspace["role"] = "owner"
        return workspace

    def get_workspace(self, workspace_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, owner_user_id, created_at, sources_only, instructions FROM workspaces WHERE id = ?",
                (workspace_id,),
            ).fetchone()
        return _workspace_row(row) if row else None

    def update_workspace(self, workspace_id: str, sources_only: bool | None = None, instructions: str | None = None, name: str | None = None) -> dict | None:
        """Change the settings that are given and leave the others."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE workspaces SET sources_only = COALESCE(?, sources_only), instructions = COALESCE(?, instructions), name = COALESCE(?, name) WHERE id = ?",
                (None if sources_only is None else int(sources_only), instructions, name, workspace_id),
            )
        return self.get_workspace(workspace_id)

    def delete_workspace(self, workspace_id: str, also: Callable[[object], None] = lambda conn: None) -> list[str]:
        """Delete a project with its chats, files and memory, all or nothing. Returns the ids of its chats. also: runs first, on the same connection."""
        chats = "SELECT id FROM conversations WHERE workspace_id = ?"
        with self._connect() as conn:
            also(conn)
            found = [row["id"] for row in conn.execute(chats, (workspace_id,)).fetchall()]
            conn.execute("DELETE FROM workspace_memory_items WHERE workspace_id = ?", (workspace_id,))
            for source, table, where in (
                ("knowledge", "user_knowledge_files", "workspace_id = ?"), ("upload", "uploaded_files", f"conversation_id IN ({chats})"),
            ):  # fmt: skip
                conn.execute(f"DELETE FROM document_chunks WHERE source = '{source}' AND file_id IN (SELECT id FROM {table} WHERE {where})", (workspace_id,))
                conn.execute(f"DELETE FROM {table} WHERE {where}", (workspace_id,))
            for table in ("messages", "user_profiles"):
                conn.execute(f"DELETE FROM {table} WHERE conversation_id IN ({chats})", (workspace_id,))
            conn.execute("DELETE FROM conversations WHERE workspace_id = ?", (workspace_id,))
            conn.execute("DELETE FROM workspace_members WHERE workspace_id = ?", (workspace_id,))
            conn.execute("DELETE FROM workspaces WHERE id = ?", (workspace_id,))
        return found

    def list_user_workspaces(self, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    w.id,
                    w.name,
                    w.owner_user_id,
                    w.created_at,
                    w.sources_only,
                    w.instructions,
                    wm.role,
                    (
                        SELECT COUNT(1)
                        FROM conversations c
                        WHERE c.workspace_id = w.id
                    ) AS conversation_count
                FROM workspaces w
                JOIN workspace_members wm ON wm.workspace_id = w.id
                WHERE wm.user_id = ?
                ORDER BY w.created_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [_workspace_row(row) for row in rows]

    def get_workspace_member(self, workspace_id: str, user_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT workspace_id, user_id, role, joined_at FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                (workspace_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def add_workspace_member(self, workspace_id: str, user_id: int, role: str = "member") -> bool:
        """Add a member; returns False if already a member."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                (workspace_id, user_id),
            ).fetchone()
            if existing:
                return False
            conn.execute(
                "INSERT INTO workspace_members (workspace_id, user_id, role) VALUES (?, ?, ?)",
                (workspace_id, user_id, role),
            )
        return True

    def add_workspace_memory_item(
        self,
        workspace_id: str,
        user_id: int,
        source_conversation_id: str | None,
        source_message_id: int | None,
        memory_type: str,
        title: str,
        content: str,
        keywords: list[str] | None = None,
        importance: float = 0.5,
    ) -> int:
        payload = json.dumps(list(keywords or []), ensure_ascii=True)
        with self._connect() as conn:
            return self._insert(
                conn,
                """
                INSERT INTO workspace_memory_items (
                    workspace_id, user_id, source_conversation_id, source_message_id,
                    memory_type, title, content, keywords_json, importance
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    workspace_id,
                    user_id,
                    source_conversation_id,
                    source_message_id,
                    (memory_type or "summary").strip().lower(),
                    (title or "Workspace memory")[:80],
                    (content or "").strip()[:1000],
                    payload,
                    float(max(min(importance, 1.0), 0.0)),
                ),
            )

    def list_workspace_memory_items(self, workspace_id: str, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, workspace_id, user_id, source_conversation_id, source_message_id,
                       memory_type, title, content, keywords_json, importance, created_at, updated_at
                FROM workspace_memory_items
                WHERE workspace_id = ?
                ORDER BY importance DESC, updated_at DESC, id DESC
                LIMIT ?
                """,
                (workspace_id, limit),
            ).fetchall()
        items: list[dict] = []
        for row in rows:
            item = dict(row)
            try:
                item["keywords"] = json.loads(item.pop("keywords_json") or "[]")
            except Exception:
                item["keywords"] = []
            items.append(item)
        return items

    def get_workspace_memory_item(self, workspace_id: str, item_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, workspace_id, user_id, memory_type, title, content FROM workspace_memory_items"
                " WHERE id = ? AND workspace_id = ?",
                (item_id, workspace_id),
            ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _forget_repeats(conn, workspace_id: str, item_id: int, changed_by: int | None) -> bool:
        """Delete the other memories in the project that say the same thing, so a change to this one really counts.

        The same sentence is stored again each time it is said, and the summary of its turn quotes it.
        With `changed_by`, only memories from that user are deleted (None = the project owner, who may change all of them).
        """
        rows = conn.execute(
            "SELECT id, user_id, memory_type, content FROM workspace_memory_items WHERE workspace_id = ?", (workspace_id,)
        ).fetchall()
        target = next((row for row in rows if row["id"] == item_id), None)
        if target is None:
            return False
        content = target["content"]
        for row in rows:
            if row["id"] == item_id or (changed_by is not None and row["user_id"] != changed_by):
                continue
            quoted = target["memory_type"] != "summary" and row["memory_type"] == "summary" and is_quoted(content, row["content"])
            if quoted or row["content"].lower() == content.lower():
                conn.execute("DELETE FROM workspace_memory_items WHERE id = ?", (row["id"],))
        return True

    def update_workspace_memory_item(
        self, workspace_id: str, item_id: int, content: str, keywords: list[str], changed_by: int | None = None
    ) -> bool:
        with self._connect() as conn:
            if not self._forget_repeats(conn, workspace_id, item_id, changed_by):
                return False
            conn.execute(
                # The title said who it came from. The text is now a person's, so Sources-Only mode may use it.
                "UPDATE workspace_memory_items SET title = ?, content = ?, keywords_json = ?, updated_at = ? WHERE id = ?",
                (CORRECTED_TITLE, content, json.dumps(keywords), utc_timestamp(), item_id),
            )
            return True

    def delete_workspace_memory_item(self, workspace_id: str, item_id: int, changed_by: int | None = None) -> bool:
        with self._connect() as conn:
            if not self._forget_repeats(conn, workspace_id, item_id, changed_by):
                return False
            return conn.execute("DELETE FROM workspace_memory_items WHERE id = ?", (item_id,)).rowcount > 0

    def search_workspace_memory(self, workspace_id: str, query: str, limit: int = 6) -> list[dict]:
        rows = self.list_workspace_memory_items(workspace_id, limit=200)
        return _rank_text_rows(
            query,
            rows,
            lambda row: " ".join(
                [
                    str(row.get("memory_type", "")),
                    str(row.get("title", "")),
                    str(row.get("content", "")),
                    " ".join(row.get("keywords") or []),
                ]
            ),
            top_k=limit,
        )

    def list_workspace_knowledge_files(self, workspace_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT f.id, f.filename, f.user_id, f.created_at
                FROM user_knowledge_files f
                WHERE f.workspace_id = ?
                ORDER BY f.id DESC
                LIMIT 50
                """,
                (workspace_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_workspace_knowledge_content(self, workspace_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, filename, content, total_chars
                FROM user_knowledge_files
                WHERE workspace_id = ?
                ORDER BY id DESC
                LIMIT 10
                """,
                (workspace_id,),
            ).fetchall()
        return [{"id": row["id"], "filename": row["filename"], "content": row["content"], "total_chars": row["total_chars"]} for row in rows]

    def list_workspace_uploaded_files(self, workspace_id: str, limit: int = 30) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT uf.id, uf.filename, uf.media_type, uf.created_at, uf.conversation_id,
                       substr(uf.extracted_text, 1, 6000) AS extracted_text, -- up to 200 files are ranked per question
                       COALESCE(uf.total_chars, CASE WHEN length(uf.extracted_text) != 6000 THEN length(uf.extracted_text) END)
                           AS total_chars
                FROM uploaded_files uf
                JOIN conversations c ON c.id = uf.conversation_id
                WHERE c.workspace_id = ?
                ORDER BY uf.id DESC
                LIMIT ?
                """,
                (workspace_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]
