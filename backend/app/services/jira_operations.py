from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg

from app.config import Settings

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS jira_issue_operations (
    run_id TEXT NOT NULL,
    item_role TEXT NOT NULL,
    item_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('outcome_unknown', 'confirmed', 'rejected')),
    issue_key TEXT,
    PRIMARY KEY (run_id, item_role),
    CHECK ((status = 'confirmed' AND issue_key IS NOT NULL)
        OR (status <> 'confirmed' AND issue_key IS NULL))
)
"""
_SCHEMA_LOCK = 674270983432454692


class JiraOperationsError(RuntimeError):
    pass


@dataclass(frozen=True)
class JiraOperation:
    item_digest: str
    status: str
    issue_key: str | None


class JiraOperations:
    """Each statement commits independently of the workflow checkpoint and Jira."""

    def __init__(self, connection: sqlite3.Connection | psycopg.Connection) -> None:
        self.connection = connection

    def _execute(self, query: str, arguments: tuple[str, ...]) -> sqlite3.Cursor | psycopg.Cursor:
        try:
            if isinstance(self.connection, psycopg.Connection):
                return self.connection.execute(query.replace("?", "%s"), arguments)
            return self.connection.execute(query, arguments)
        except (sqlite3.Error, psycopg.Error) as exc:
            raise JiraOperationsError("Could not update the Jira operation records.") from exc

    def get(self, run_id: str, role: str) -> JiraOperation | None:
        row = self._execute(
            """
            SELECT item_digest, status, issue_key FROM jira_issue_operations
            WHERE run_id = ? AND item_role = ?
            """,
            (run_id, role),
        ).fetchone()
        return JiraOperation(*row) if row else None

    def claim(self, run_id: str, role: str, item_digest: str) -> bool:
        # Persist the uncertainty before the one request that might create the item.
        cursor = self._execute(
            """
            INSERT INTO jira_issue_operations (run_id, item_role, item_digest, status)
            VALUES (?, ?, ?, 'outcome_unknown')
            ON CONFLICT (run_id, item_role) DO UPDATE SET status = 'outcome_unknown'
            WHERE jira_issue_operations.status = 'rejected'
                AND jira_issue_operations.item_digest = excluded.item_digest
            """,
            (run_id, role, item_digest),
        )
        return cursor.rowcount == 1

    def reject(self, run_id: str, role: str, item_digest: str) -> None:
        self._execute(
            """
            UPDATE jira_issue_operations SET status = 'rejected'
            WHERE run_id = ? AND item_role = ? AND item_digest = ?
                AND status = 'outcome_unknown'
            """,
            (run_id, role, item_digest),
        )

    def confirm(self, run_id: str, role: str, item_digest: str, issue_key: str) -> bool:
        cursor = self._execute(
            """
            INSERT INTO jira_issue_operations (run_id, item_role, item_digest, status, issue_key)
            VALUES (?, ?, ?, 'confirmed', ?)
            ON CONFLICT (run_id, item_role) DO UPDATE SET
                status = 'confirmed', issue_key = excluded.issue_key
            WHERE jira_issue_operations.item_digest = excluded.item_digest
                AND (jira_issue_operations.status <> 'confirmed'
                    OR jira_issue_operations.issue_key = excluded.issue_key)
            """,
            (run_id, role, item_digest, issue_key),
        )
        return cursor.rowcount == 1


@contextmanager
def open_jira_operations(config: Settings) -> Iterator[JiraOperations]:
    try:
        if config.checkpoint_backend == "postgres":
            with psycopg.connect(config.database_url, autocommit=True) as connection:
                with connection.transaction():
                    # Serialize initial schema setup across fresh processes.
                    connection.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK,))
                    connection.execute(_CREATE_TABLE)
                yield JiraOperations(connection)
            return

        # Also use SQLite for external writes when graph checkpoints are in memory.
        path = Path(config.checkpoint_sqlite_path).expanduser()
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(path, isolation_level=None, timeout=10)) as connection:
            connection.execute(_CREATE_TABLE)
            yield JiraOperations(connection)
    except (OSError, sqlite3.Error, psycopg.Error) as exc:
        raise JiraOperationsError("Could not open the Jira operation records.") from exc
