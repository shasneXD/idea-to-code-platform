from __future__ import annotations

import hashlib
import os
import re
import tempfile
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


class CodingWorkspace:
    """Run-scoped local workspace with path, size and secret-file protections."""

    def __init__(self, run_id: str, root: str | Path | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", run_id):
            raise WorkspaceError("Run ID contains unsupported characters.")
        self.root = Path(root or settings.coding_workspace_root).expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.path = (self.root / run_id).resolve()
        if self.path.parent != self.root:
            raise WorkspaceError("Workspace path escaped its configured root.")
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path, 0o700)

    def _safe_target(self, relative_path: str) -> Path:
        candidate = PurePosixPath(relative_path)
        if (
            candidate.is_absolute()
            or "\\" in relative_path
            or "\x00" in relative_path
            or not candidate.parts
            or any(part in {"", ".", ".."} for part in candidate.parts)
        ):
            raise WorkspaceError("Generated file path must be a safe relative path.")
        if any(part in EXCLUDED_DIRS or part in EXCLUDED_NAMES for part in candidate.parts):
            raise WorkspaceError("Generated files may not target dependency, hidden, or secret paths.")
        if any(part.startswith(".") for part in candidate.parts):
            raise WorkspaceError("Generated files may not target hidden paths.")
        lexical_target = self.path / Path(*candidate.parts)
        current = self.path
        for part in candidate.parts:
            current = current / part
            if current.is_symlink():
                raise WorkspaceError("Generated files may not follow symbolic links.")
        target = lexical_target.resolve()
        if self.path not in target.parents:
            raise WorkspaceError("Generated file path escaped the run workspace.")
        return target

    def inspect(self, *, priority_filenames: set[str] | None = None) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        used_bytes = 0
        paths = sorted(self.path.rglob("*"))
        if priority_filenames:
            paths.sort(key=lambda p: p.name not in priority_filenames)
        for path in paths:
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(self.path)
            if any(part in EXCLUDED_DIRS or part in EXCLUDED_NAMES or part.startswith(".") for part in relative.parts):
                continue
            if any(path.name.endswith(suffix) for suffix in EXCLUDED_SUFFIXES):
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if any(pattern.search(content) for pattern in SECRET_PATTERNS):
                continue
            encoded = content.encode("utf-8")
            if used_bytes + len(encoded) > MAX_CONTEXT_BYTES:
                if priority_filenames:
                    continue
                break
            used_bytes += len(encoded)
            files.append({
                "path": relative.as_posix(),
                "content": content,
                "sha256": hashlib.sha256(encoded).hexdigest(),
            })
        return files

    def write_files(
        self,
        files: list[dict[str, str]],
        *,
        allowed_existing_paths: set[str] | None = None,
    ) -> list[dict[str, str]]:
        if not files or len(files) > MAX_FILES_PER_TASK:
            raise WorkspaceError(f"A task must generate between 1 and {MAX_FILES_PER_TASK} files.")
        seen: set[str] = set()
        validated: list[tuple[str, str, Path]] = []
        for item in files:
            relative = item["path"]
            if relative in seen:
                raise WorkspaceError("A task returned the same path more than once.")
            seen.add(relative)
            content = item["content"]
            if len(content.encode("utf-8")) > MAX_FILE_BYTES:
                raise WorkspaceError("Generated file exceeds the 100 KB limit.")
            if any(pattern.search(content) for pattern in SECRET_PATTERNS):
                raise WorkspaceError("Generated file resembles a credential or private key and was blocked.")
            target = self._safe_target(relative)
            if target.exists() and (allowed_existing_paths is None or relative not in allowed_existing_paths):
                raise WorkspaceError("An existing file may only be updated when retrieved into this task's RAG context.")
            validated.append((relative, content, target))

        written: list[dict[str, str]] = []
        for relative, content, target in validated:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor, temporary_path = tempfile.mkstemp(prefix=".i2c-", dir=target.parent)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as temporary_file:
                    temporary_file.write(content)
                    temporary_file.flush()
                    os.fsync(temporary_file.fileno())
                os.replace(temporary_path, target)
            except Exception:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
                Path(temporary_path).unlink(missing_ok=True)
                raise
            written.append({
                "path": relative,
                "purpose": item.get("purpose", "Generated implementation file"),
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            })
        return written

