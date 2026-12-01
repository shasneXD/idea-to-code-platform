"""Capture the exact workspace observed by verification and its source reviewer."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Any

from app.services.coding_workspace import (
    EXCLUDED_DIRS,
    EXCLUDED_NAMES,
    SECRET_PATTERNS,
    CodingWorkspace,
)
from app.services.verification_sandbox import snapshot_workspace

_CREDENTIAL_FILES = EXCLUDED_NAMES | {".npmrc", ".netrc", ".pypirc", ".git-credentials"}
_CREDENTIAL_DIRECTORIES = {".aws", ".ssh"}
_BYTE_PATTERNS = tuple(re.compile(pattern.pattern.encode("ascii")) for pattern in SECRET_PATTERNS)


@dataclass(frozen=True)
class VerificationSnapshot:
    workspace: CodingWorkspace
    original_root: Path
    digest: str
    security_findings: tuple[str, ...]

    @property
    def path(self) -> Path:
        return self.workspace.path

    def inspect(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.workspace.inspect(**kwargs)


class VerificationSnapshotError(ValueError):
    pass


def _excluded_findings(source: Path) -> list[str]:
    findings = []
    for directory, children, files, parent_fd in os.fwalk(source, follow_symlinks=False):
        parent = Path(directory).relative_to(source)
        for name in [*children, *files]:
            relative = (parent / name).as_posix()
            if name in _CREDENTIAL_FILES or name in _CREDENTIAL_DIRECTORIES or name.startswith(".env."):
                findings.append(f"Secret/config file present: {relative}")
            elif name not in EXCLUDED_DIRS and stat.S_ISLNK(os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode):
                findings.append(f"Symlink not allowed: {relative}")
        children[:] = [name for name in children if name not in EXCLUDED_DIRS and name not in _CREDENTIAL_DIRECTORIES]
    return findings


def _embedded_findings(archive: tarfile.TarFile) -> list[str]:
    findings = []
    for member in archive:
        if not member.isfile():
            continue
        source = archive.extractfile(member)
        if source is None:
            raise VerificationSnapshotError("A regular workspace file could not be read from the snapshot.")
        with source:
            overlap = b""
            while chunk := source.read(128 * 1024):
                sample = overlap + chunk
                if any(pattern.search(sample) for pattern in _BYTE_PATTERNS):
                    findings.append(f"Possible embedded credential: {member.name}")
                    break
                overlap = sample[-512:]
    return findings


@contextmanager
def capture_verification_snapshot(workspace: CodingWorkspace) -> Iterator[VerificationSnapshot]:
    """Use a single private capture for source review and every isolated command."""
    with TemporaryDirectory(prefix="i2c-verification-") as temporary, TemporaryFile() as capture:
        try:
            ignored = sorted(_excluded_findings(workspace.path))
            snapshot_workspace(workspace.path, capture)
            capture.seek(0)
            digest = hashlib.sha256(b"i2c-verification-snapshot-v1\0")
            digest.update(json.dumps(ignored).encode())
            while chunk := capture.read(128 * 1024):
                digest.update(chunk)
            capture.seek(0)
            selected = CodingWorkspace(workspace.path.name, Path(temporary) / "workspaces")
            with tarfile.open(fileobj=capture, mode="r:") as archive:
                findings = (*ignored, *_embedded_findings(archive))
                if not findings:
                    archive.extractall(selected.path, filter="data")
        except (OSError, ValueError, tarfile.TarError) as exc:
            raise VerificationSnapshotError("Workspace could not be captured safely for verification.") from exc
        yield VerificationSnapshot(selected, workspace.root, digest.hexdigest(), findings)
