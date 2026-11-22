"""Live feedback for the single-process local verification worker."""
import logging
from contextlib import contextmanager
from threading import Lock

_log = logging.getLogger("uvicorn.error")
_lock = Lock()
_active: dict[str, str] = {}


class VerificationBusy(Exception):
    pass


def current(run_id: str) -> str | None:
    with _lock:
        return _active.get(run_id)


def report(run_id: str, step: str) -> None:
    with _lock:
        if run_id in _active:
            _active[run_id] = step
    _log.info("Verification %s | %s", run_id, step)


@contextmanager
def track(run_id: str):
    with _lock:
        if run_id in _active:
            raise VerificationBusy(run_id)
        _active[run_id] = "Preparing verification"
    try:
        yield
    finally:
        with _lock:
            del _active[run_id]
