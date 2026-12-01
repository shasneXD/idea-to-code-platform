"""Snapshot a selected coding workspace for the isolated verifier."""

from __future__ import annotations

import json
import os
import posixpath
import stat
import tarfile
from ipaddress import ip_address
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from typing import BinaryIO
from urllib.parse import urlsplit

import httpx

from app.services.coding_workspace import EXCLUDED_NAMES
from app.services.verification_worker import (
    CONTAINER_TIMEOUT_SECONDS,
    MAX_ARCHIVE_BYTES,
    MAX_OUTPUT_BYTES,
    CommandResult,
    RunnerUnavailable,
    load_broker_token,
    ready_docker_engine,
    run_container,
    valid_request,
)

MAX_ARCHIVE_ENTRIES = 30_000
MAX_BROKER_RESPONSE = 64 * 1024
IGNORED_DIRECTORIES = {
    ".git", ".idea-to-code", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache",
}
IGNORED_FILES = EXCLUDED_NAMES | {".npmrc", ".pypirc", ".netrc", ".DS_Store"}
INSTALL_COMMAND = "docker compose build verifier"


def runner_available() -> bool:
    return runner_readiness() is None


def _broker_configuration() -> tuple[str, dict[str, str]] | None:
    broker = os.getenv("IDEA_TO_CODE_VERIFICATION_BROKER")
    if not broker:
        return None
    try:
        endpoint = urlsplit(broker)
        if (not endpoint.hostname or endpoint.username is not None or endpoint.password is not None
                or endpoint.query or endpoint.fragment or endpoint.scheme not in {"http", "https"}):
            raise ValueError
    except ValueError as exc:
        raise RunnerUnavailable("The verification broker URL is invalid.") from exc
    hostname = endpoint.hostname
    loopback = hostname == "localhost"
    try:
        loopback = loopback or ip_address(hostname).is_loopback
    except ValueError:
        pass
    internal = hostname == "verifier" and os.getenv("IDEA_TO_CODE_COMPOSE") == "1"
    if endpoint.scheme == "http" and not (loopback or internal):
        raise RunnerUnavailable("A remote verification broker requires HTTPS.")
    return broker.rstrip("/"), {"Authorization": f"Bearer {load_broker_token()}", "Accept-Encoding": "identity"}


def _bounded_broker_json(response: httpx.Response) -> dict:
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=8192):
        body.extend(chunk)
        if len(body) > MAX_BROKER_RESPONSE:
            raise RunnerUnavailable("The verification broker returned an oversized response.")
    result = json.loads(body)
    if not isinstance(result, dict):
        raise RunnerUnavailable("The verification broker returned an invalid response.")
    return result


def runner_readiness() -> str | None:
    """Return the live runner blocker if verification cannot reach its engine."""
    try:
        broker = _broker_configuration()
        if broker is None:
            ready_docker_engine()
            return None
        url, headers = broker
        with httpx.stream("GET", f"{url}/ready", headers=headers, timeout=6, trust_env=False) as response:
            if response.status_code == 401:
                return "Authentication with the verification broker failed."
            if response.status_code == 503:
                detail = _bounded_broker_json(response).get("detail")
                return detail if isinstance(detail, str) and len(detail) <= 300 else "The verification broker is not ready."
            response.raise_for_status()
            if _bounded_broker_json(response).get("status") != "ready":
                return "The verification broker did not confirm readiness."
    except RunnerUnavailable as exc:
        return str(exc)
    except (httpx.HTTPError, ValueError):
        return "Could not reach the isolated verification runner. Check the verifier service and try again."
    return None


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
    try:
        directory = project.relative_to(workspace).as_posix()
        if not valid_request(operation, directory):
            return CommandResult(blocked="Invalid verification operation or project directory.")
        broker = _broker_configuration()
        engine = ready_docker_engine() if broker is None else None
        with TemporaryFile() as snapshot:
            snapshot_workspace(workspace, snapshot)
            length = snapshot.tell()
            snapshot.seek(0)
            if broker is None:
                return run_container(snapshot, operation, directory, engine=engine)
            url, authorization = broker
            with httpx.stream(
                "POST", f"{url}/verify", content=iter(lambda: snapshot.read(64 * 1024), b""),
                headers=authorization | {
                    "Content-Length": str(length),
                    "X-Verification-Operation": json.dumps([operation, directory]),
                },
                timeout=CONTAINER_TIMEOUT_SECONDS + 10,
                trust_env=False,
            ) as response:
                if response.status_code == 401:
                    return CommandResult(blocked="Authentication with the verification broker failed.")
                if response.status_code != 503:
                    response.raise_for_status()
                result = _bounded_broker_json(response)
                code, output, blocked = result.get("exit_code"), result.get("output"), result.get("blocked")
                if ((code is not None and type(code) is not int) or not isinstance(output, str)
                        or len(output) > MAX_OUTPUT_BYTES or (blocked is not None and not isinstance(blocked, str))
                        or (blocked is not None and len(blocked) > 300)
                        or (code is None and blocked is None)):
                    raise RunnerUnavailable("The verification broker returned an invalid result.")
                return CommandResult(code, output, blocked)
    except RunnerUnavailable as exc:
        return CommandResult(blocked=str(exc))
    except httpx.HTTPError:
        return CommandResult(blocked="Could not reach the isolated verification runner. Check the verifier service and try again.")
    except (OSError, TypeError, ValueError) as exc:
        return CommandResult(blocked=f"Could not prepare the verification workspace: {exc}")
