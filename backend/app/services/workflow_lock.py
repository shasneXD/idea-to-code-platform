"""Serialize mutations of a checkpoint thread across API workers."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

import psycopg

from app.config import settings


class WorkflowBusy(Exception):
    pass


_active_runs: set[str] = set()
_active_runs_lock = Lock()


@contextmanager
def lock_workflow(run_id: str):
    digest = hashlib.sha256(run_id.encode()).digest()
    if settings.checkpoint_backend == "postgres":
        lock_id = int.from_bytes(digest[:8], "big", signed=True)
        with psycopg.connect(settings.database_url, autocommit=True) as connection:
            locked = connection.execute("SELECT pg_try_advisory_lock(%s)", (lock_id,)).fetchone()
            if not locked or not locked[0]:
                raise WorkflowBusy
            yield
        return
    if settings.checkpoint_backend == "sqlite":
        import fcntl

        database = Path(settings.checkpoint_sqlite_path).expanduser().resolve()
        lock_dir = database.with_name(f"{database.name}.locks")
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (lock_dir / digest.hex()).open("ab") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise WorkflowBusy from exc
            yield
        return
    with _active_runs_lock:
        if run_id in _active_runs:
            raise WorkflowBusy
        _active_runs.add(run_id)
    try:
        yield
    finally:
        with _active_runs_lock:
            _active_runs.remove(run_id)
