import json
from pathlib import Path

from .database import open_database


class LiveDataStore:
    def __init__(self, db_path: Path | None = None, database_url: str | None = None):
        self.db = open_database(db_path, database_url)
        self._init_db()

    def _connect(self):
        return self.db.connect()

    def _init_db(self) -> None:
        with self._connect() as conn:
            self.db.begin_schema_change(conn)
            self.db.create(
                conn,
                """
                CREATE TABLE IF NOT EXISTS live_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """,
            )

    def upsert_snapshot(self, source_type: str, source_key: str, payload: dict) -> None:
        payload_json = json.dumps(payload, ensure_ascii=True)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO live_data (source_type, source_key, payload)
                VALUES (?, ?, ?)
                """,
                (source_type, source_key, payload_json),
            )
            conn.execute(
                """
                DELETE FROM live_data
                WHERE id NOT IN (
                    SELECT id
                    FROM live_data
                    WHERE source_type = ? AND source_key = ?
                    ORDER BY id DESC
                    LIMIT 1
                ) AND source_type = ? AND source_key = ?
                """,
                (source_type, source_key, source_type, source_key),
            )

    def get_latest(self, source_type: str, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source_key, payload, created_at
                FROM live_data
                WHERE source_type = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (source_type, limit),
            ).fetchall()
        results: list[dict] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except Exception:
                payload = {"raw": row["payload"]}
            results.append(
                {
                    "source_key": row["source_key"],
                    "payload": payload,
                    "created_at": row["created_at"],
                }
            )
        return results
