"""Snapshot a selected coding workspace for the isolated verifier."""

from __future__ import annotations

import json
import os
import posixpath
import shutil
import stat
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from typing import BinaryIO

import httpx

from app.services.coding_workspace import EXCLUDED_NAMES
from app.services.verification_worker import (
    CONTAINER_TIMEOUT_SECONDS,
    MAX_ARCHIVE_BYTES,
    CommandResult,
    run_container,
)

MAX_ARCHIVE_ENTRIES = 30_000
IGNORED_DIRECTORIES = {
    ".git", ".idea-to-code", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache",
}
IGNORED_FILES = EXCLUDED_NAMES | {".npmrc", ".pypirc", ".netrc", ".DS_Store"}
INSTALL_COMMAND = "docker compose build verifier"


def runner_available() -> bool:
    return bool(os.getenv("IDEA_TO_CODE_VERIFICATION_BROKER") or shutil.which("docker"))


def _ignored(name: str) -> bool:
    return name in IGNORED_FILES or name.startswith(".env.")


def snapshot_workspace(workspace: Path, destination: BinaryIO) -> None:
    """Never follow links or include a special file while reading the host workspace."""
    count = 0
    with tarfile.open(fileobj=destination, mode="w", dereference=False) as archive:
        for current, directories, files, parent_fd in os.fwalk(workspace, follow_symlinks=False):
            directories[:] = sorted(
                name for name in directories if name not in IGNORED_DIRECTORIES and not _ignored(name)
            )
            parent = Path(current).relative_to(workspace)
            for name in [*directories, *sorted(files)]:
                if _ignored(name):
                    continue
                relative = PurePosixPath(parent, name)
                details = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                entry = tarfile.TarInfo(relative.as_posix())
                if stat.S_ISDIR(details.st_mode):
                    entry.type = tarfile.DIRTYPE
                    entry.mode = 0o700
                elif stat.S_ISLNK(details.st_mode) and "node_modules" in relative.parts:
                    # npm's executable links and workspace dependencies use relative links.
                    link = os.readlink(name, dir_fd=parent_fd)
                    target = PurePosixPath(posixpath.normpath(str(relative.parent / link)))
                    if target.is_absolute() or ".." in target.parts or any(_ignored(p) for p in target.parts):
                        continue
                    entry.type = tarfile.SYMTYPE
                    entry.linkname = link
                elif stat.S_ISREG(details.st_mode):
                    entry.type = tarfile.REGTYPE
                    entry.size = details.st_size
                    entry.mode = 0o600 | (details.st_mode & stat.S_IXUSR)
                else:
                    continue
                count += 1
                # Reserve room for tar entry metadata and trailing blocks.
                if count > MAX_ARCHIVE_ENTRIES or archive.offset + entry.size + 20_480 > MAX_ARCHIVE_BYTES:
                    raise ValueError("The verification workspace exceeds 192 MiB or 30,000 entries.")
                if entry.isfile():
                    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
                    with os.fdopen(descriptor, "rb") as source:
                        opened = os.fstat(source.fileno())
                        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (details.st_dev, details.st_ino):
                            raise ValueError(f"File changed while preparing verification: {relative}")
                        archive.addfile(entry, source)
                else:
                    archive.addfile(entry)


def run_isolated(workspace: Path, project: Path, operation: str) -> CommandResult:
    broker = os.getenv("IDEA_TO_CODE_VERIFICATION_BROKER")
    if not runner_available():
        return CommandResult(blocked="Docker is required for isolated verification. Run the Docker Compose stack to enable checks.")
    try:
        directory = project.relative_to(workspace).as_posix()
        with TemporaryFile() as snapshot:
            snapshot_workspace(workspace, snapshot)
            length = snapshot.tell()
            snapshot.seek(0)
            if not broker:
                return run_container(snapshot, operation, directory)
            response = httpx.post(
                f"{broker.rstrip('/')}/verify",
                content=iter(lambda: snapshot.read(64 * 1024), b""),
                headers={
                    "Content-Length": str(length),
                    "X-Verification-Operation": json.dumps([operation, directory]),
                },
                timeout=CONTAINER_TIMEOUT_SECONDS + 10,
                trust_env=False,
            )
            if response.status_code == 503:
                return CommandResult(blocked="The isolated verification runner is busy. Try again shortly.")
            response.raise_for_status()
            return CommandResult(**response.json())
    except httpx.HTTPError:
        return CommandResult(blocked="Could not reach the isolated verification runner. Check the verifier service and try again.")
    except (OSError, TypeError, ValueError) as exc:
        return CommandResult(blocked=f"Could not prepare the verification workspace: {exc}")
