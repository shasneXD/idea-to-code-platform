from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from fcntl import LOCK_EX, flock
from pathlib import Path, PurePosixPath
from typing import Any

from app.config import settings

MAX_CONTEXT_BYTES = 80_000
MAX_FILE_BYTES = 100_000
MAX_FILES_PER_TASK = 20
EXCLUDED_DIRS = {".git", ".idea-to-code", "node_modules", ".venv", "venv", "dist", "build", "__pycache__"}
EXCLUDED_NAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}
EXCLUDED_SUFFIXES = {".lock", ".map", ".min.js", ".min.css", ".pyc"}
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{30,}\b"),
)


class WorkspaceError(ValueError):
    pass


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _ensure_directory(path: Path) -> None:
    if path.is_dir():
        return
    _ensure_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    _sync_directory(path.parent)


def _atomic_write(path: Path, content: bytes) -> None:
    _ensure_directory(path.parent)
    descriptor, temporary_path = tempfile.mkstemp(prefix=".i2c-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
        _sync_directory(path.parent)
    finally:
        Path(temporary_path).unlink(missing_ok=True)


def _current_digest(target: Path, relative_path: str) -> str | None:
    try:
        file_stat = target.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > MAX_FILE_BYTES:
        raise WorkspaceError(f"Workspace target {relative_path!r} is no longer a supported file.")
    with target.open("rb") as source:
        return _sha256(source.read(MAX_FILE_BYTES + 1))


class CodingWorkspace:
    """Run-scoped local workspace with path, size and secret-file protections."""

    def __init__(self, run_id: str, root: str | Path | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", run_id):
            raise WorkspaceError("Run ID contains unsupported characters.")
        self.root = Path(root or settings.coding_workspace_root).expanduser().resolve()
        _ensure_directory(self.root)
        os.chmod(self.root, 0o700)
        self.path = self.root / run_id
        if self.path.is_symlink():
            raise WorkspaceError("Workspace path escaped its configured root.")
        _ensure_directory(self.path)
        os.chmod(self.path, 0o700)
        self.journal = self.root / ".task-journal" / run_id

    def _safe_target(self, relative_path: str) -> Path:
        candidate = PurePosixPath(relative_path)
        if (
            candidate.is_absolute()
            or "\\" in relative_path
            or "\x00" in relative_path
            or not candidate.parts
            or any(part in {"", ".", ".."} for part in candidate.parts)
            or relative_path != candidate.as_posix()
        ):
            raise WorkspaceError("Generated file path must be a safe relative path.")
        if any(part in EXCLUDED_DIRS or part in EXCLUDED_NAMES for part in candidate.parts):
            raise WorkspaceError("Generated files may not target dependency, hidden, or secret paths.")
        if any(part.startswith(".") for part in candidate.parts):
            raise WorkspaceError("Generated files may not target hidden paths.")
        lexical_target = self.path / Path(*candidate.parts)
        current = self.path
        for part in candidate.parts:
            if current.exists() and not current.is_dir():
                raise WorkspaceError("Generated file parent must be a directory.")
            current = current / part
            if current.is_symlink():
                raise WorkspaceError("Generated files may not follow symbolic links.")
        target = lexical_target.resolve()
        if self.path not in target.parents:
            raise WorkspaceError("Generated file path escaped the run workspace.")
        return target

    def inventory(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for directory, subdirectories, filenames in os.walk(self.path):
            subdirectories[:] = sorted(
                name for name in subdirectories
                if not name.startswith(".") and name not in EXCLUDED_DIRS and name not in EXCLUDED_NAMES
            )
            for name in sorted(filenames):
                if (
                    name.startswith(".")
                    or name in EXCLUDED_NAMES
                    or any(name.endswith(suffix) for suffix in EXCLUDED_SUFFIXES)
                ):
                    continue
                path = Path(directory) / name
                try:
                    entry = path.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(entry.st_mode):
                    entries.append({"path": path.relative_to(self.path).as_posix(), "size": entry.st_size})
        return sorted(entries, key=lambda item: item["path"])

    def inspect(
        self,
        *,
        priority_filenames: set[str] | None = None,
        candidates: Sequence[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        entries = list(candidates) if candidates is not None else self.inventory()
        if priority_filenames:
            entries.sort(key=lambda item: PurePosixPath(item["path"]).name not in priority_filenames)
        files: list[dict[str, Any]] = []
        remaining = MAX_CONTEXT_BYTES
        for item in entries:
            if item["size"] > remaining:
                continue
            try:
                path = self._safe_target(item["path"])
                if not stat.S_ISREG(path.lstat().st_mode):
                    continue
                with path.open("rb") as source:
                    encoded = source.read(remaining + 1)
                content = encoded.decode("utf-8")
            except (UnicodeDecodeError, OSError, WorkspaceError):
                continue
            if len(encoded) > remaining or "\x00" in content or any(pattern.search(content) for pattern in SECRET_PATTERNS):
                continue
            remaining -= len(encoded)
            files.append({
                "path": item["path"],
                "content": content,
                "sha256": _sha256(encoded),
            })
        return files

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        _ensure_directory(self.journal)
        descriptor = os.open(
            self.journal / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600,
        )
        with os.fdopen(descriptor, "rb+") as lock:
            flock(lock, LOCK_EX)
            yield

    def _prepare_files(
        self,
        files: list[dict[str, str]],
        *,
        allowed_existing_paths: set[str] | None = None,
        expected_hashes: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        if not files or len(files) > MAX_FILES_PER_TASK:
            raise WorkspaceError(f"A task must generate between 1 and {MAX_FILES_PER_TASK} files.")
        editable_paths = allowed_existing_paths or set()
        seen: set[str] = set()
        validated: list[dict[str, Any]] = []
        for item in files:
            relative = item["path"]
            if relative in seen:
                raise WorkspaceError("A task returned the same path more than once.")
            seen.add(relative)
            content = item["content"]
            encoded = content.encode("utf-8")
            if len(encoded) > MAX_FILE_BYTES:
                raise WorkspaceError("Generated file exceeds the 100 KB limit.")
            if any(pattern.search(content) for pattern in SECRET_PATTERNS):
                raise WorkspaceError("Generated file resembles a credential or private key and was blocked.")
            target = self._safe_target(relative)
            before = _current_digest(target, relative)
            if before is not None and relative not in editable_paths:
                raise WorkspaceError("An existing file may only be updated when retrieved into this task's editable context.")
            if expected_hashes is not None and relative in expected_hashes and expected_hashes[relative] != before:
                raise WorkspaceError(f"Workspace file {relative!r} changed after it was retrieved.")
            validated.append({
                "path": relative,
                "content": content,
                "purpose": item.get("purpose", "Generated implementation file"),
                "before_sha256": before,
                "sha256": _sha256(encoded),
            })
        if any(parent.as_posix() in seen for relative in seen for parent in PurePosixPath(relative).parents):
            raise WorkspaceError("A task cannot use the same path as both a file and a directory.")
        return validated

    def _apply_files(self, files: list[dict[str, Any]]) -> list[dict[str, str]]:
        pending: list[tuple[Path, bytes]] = []
        already_applied: set[Path] = set()
        for file in files:
            target = self._safe_target(file["path"])
            current = _current_digest(target, file["path"])
            encoded = file["content"].encode("utf-8")
            if _sha256(encoded) != file["sha256"]:
                raise WorkspaceError(f"Staged content for {file['path']!r} failed its checksum.")
            if current == file["sha256"]:
                already_applied.add(target.parent)
            elif current == file["before_sha256"]:
                pending.append((target, encoded))
            else:
                raise WorkspaceError(
                    f"Workspace file {file['path']!r} differs from both recorded versions. "
                    "Restore its before or after version before retrying the task."
                )
        for directory in already_applied:
            _sync_directory(directory)
        for target, content in pending:
            _atomic_write(target, content)
        return [
            {key: file[key] for key in ("path", "purpose", "sha256")}
            for file in files
        ]

    def write_files(
        self,
        files: list[dict[str, str]],
        *,
        allowed_existing_paths: set[str] | None = None,
    ) -> list[dict[str, str]]:
        with self._write_lock():
            validated = self._prepare_files(files, allowed_existing_paths=allowed_existing_paths)
            return self._apply_files(validated)

    def _task_path(self, index: int) -> Path:
        return self.journal / f"task-{index}.json"

    def _resume_task(self, record_path: Path, jira_task_key: str) -> dict[str, Any] | None:
        try:
            record = json.loads(record_path.read_bytes())
        except FileNotFoundError:
            return None
        if record["result"]["jira_task_key"] != jira_task_key:
            raise WorkspaceError("The staged coding task does not match the checkpoint's Jira task.")
        _sync_directory(record_path.parent)
        return {**record["result"], "files": self._apply_files(record["changes"])}

    def resume_task(self, *, index: int, jira_task_key: str) -> dict[str, Any] | None:
        """Reconcile an interrupted write or replay its result before regenerating code."""
        with self._write_lock():
            return self._resume_task(self._task_path(index), jira_task_key)

    def apply_task(
        self,
        *,
        index: int,
        result: dict[str, Any],
        files: list[dict[str, str]],
        expected_hashes: dict[str, str],
    ) -> dict[str, Any]:
        with self._write_lock():
            record_path = self._task_path(index)
            recovered = self._resume_task(record_path, result["jira_task_key"])
            if recovered is not None:
                return recovered
            changes = self._prepare_files(
                files,
                allowed_existing_paths=set(expected_hashes),
                expected_hashes=expected_hashes,
            )
            record = {"result": result, "changes": changes}
            _atomic_write(record_path, json.dumps(record, ensure_ascii=False).encode("utf-8"))
            return {**result, "files": self._apply_files(changes)}

