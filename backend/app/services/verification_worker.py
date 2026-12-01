"""Run fixed checks inside short-lived containers and broker them for Compose."""

from __future__ import annotations

import json
import os
import selectors
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from tempfile import TemporaryFile
from threading import BoundedSemaphore
from typing import BinaryIO

MAX_ARCHIVE_BYTES = 192 * 1024 * 1024
MAX_OUTPUT_BYTES = 8_192
COMMAND_TIMEOUT_SECONDS = 120
CONTAINER_TIMEOUT_SECONDS = COMMAND_TIMEOUT_SECONDS + 20
DEFAULT_IMAGE = "idea-to-code-verification:local"
JOB_SCRATCH = Path("/scratch")
WORDPRESS_HOME = Path("/opt/wordpress")
WORDPRESS_CORE_CACHE = Path(".wordpress-playground/custom-3c939f69.zip")
COMMANDS = {
    **{f"npm:{name}": ("npm", "run", name)
       for name in ("test", "lint", "typecheck", "type-check", "type-checks", "build")},
    # Load the installed pytest first, then allow test imports from the project root.
    "pytest": ("python", "-I", "-c",
               "import sys, pytest; sys.path.insert(0, '.'); raise SystemExit(pytest.main(['-q']))"),
    "ruff": ("python", "-I", "-m", "ruff", "check", "."),
    **{f"wordpress:{name}": ("wp-playground-cli", "run-blueprint", "--site-url=http://theme.test",
                            f"--blueprint={name}.json", "--blueprint-may-read-adjacent-files")
       for name in ("blueprint", "commerce")},
}


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None = None
    output: str = ""
    blocked: str | None = None


def valid_request(operation: str, directory: str) -> bool:
    path = PurePosixPath(directory)
    return (operation in COMMANDS and 0 < len(directory) <= 512 and not path.is_absolute()
            and ".." not in path.parts and "\\" not in directory and "\x00" not in directory
            and (not operation.startswith("wordpress:") or directory == "."))


def container_command(docker: str, name: str, image: str, operation: str, directory: str) -> list[str]:
    return [
        docker, "run", "--rm", "--init", "--pull=never", "--interactive", "--name", name,
        "--label", "com.idea-to-code.verification=1", "--log-driver", "none",
        "--network", "none", "--user", "65532:65532", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--pids-limit", "128", "--memory", "768m", "--memory-swap", "768m", "--cpus", "1.0",
        "--ulimit", "nofile=1024:1024", "--ulimit", "core=0:0",
        "--tmpfs", "/scratch:rw,exec,nosuid,nodev,size=384m,mode=1777",
        "--entrypoint", "/usr/local/bin/python", image, "/opt/verification/worker.py",
        "check", operation, directory,
    ]


def _stream_process(command: list[str], archive: BinaryIO) -> CommandResult:
    deadline = time.monotonic() + CONTAINER_TIMEOUT_SECONDS
    tail = bytearray()
    with subprocess.Popen(command, stdin=archive, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as process:
        assert process.stdout is not None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while (remaining := deadline - time.monotonic()) > 0:
                    if not selector.select(remaining):
                        break
                    chunk = os.read(process.stdout.fileno(), MAX_OUTPUT_BYTES)
                    if not chunk:
                        return CommandResult(process.wait(timeout=max(deadline - time.monotonic(), 0)),
                                             tail.decode("utf-8", errors="replace").strip())
                    tail.extend(chunk)
                    del tail[:-MAX_OUTPUT_BYTES]
            raise subprocess.TimeoutExpired(command, CONTAINER_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            return CommandResult(124, tail.decode("utf-8", errors="replace").strip())


def run_container(archive: BinaryIO, operation: str, directory: str) -> CommandResult:
    if not valid_request(operation, directory):
        return CommandResult(blocked="Invalid verification operation or project directory.")
    docker = shutil.which("docker")
    if not docker:
        return CommandResult(blocked="Docker is required for isolated verification.")
    image = os.getenv("IDEA_TO_CODE_VERIFICATION_IMAGE", DEFAULT_IMAGE)
    name = f"i2c-verification-{uuid.uuid4().hex}"
    try:
        result = _stream_process(container_command(docker, name, image, operation, directory), archive)
    except OSError as exc:
        return CommandResult(blocked=f"Could not start isolated verification: {exc}")
    if result.exit_code == 124:
        try:
            subprocess.run([docker, "rm", "--force", name], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if result.exit_code == 125:
        return CommandResult(output=result.output, blocked=(
            "Could not start the verification container. Start Docker and run docker compose build verifier."
        ))
    return result


def run_check(operation: str, directory: str) -> int:
    if not valid_request(operation, directory):
        return 126
    home = JOB_SCRATCH / "home"
    workspace = JOB_SCRATCH / "workspace"
    temporary = JOB_SCRATCH / "tmp"
    try:
        for path in (home, workspace, temporary):
            path.mkdir(mode=0o700)
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
            archive.extractall(workspace, filter="data")
        project = (workspace / directory).resolve()
        if not project.is_relative_to(workspace) or not project.is_dir():
            raise ValueError("Project directory is missing from the workspace snapshot.")
        env = {
            "PATH": "/opt/wordpress/node_modules/.bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home), "TMPDIR": str(temporary), "CI": "true", "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
        if operation == "pytest":
            env["PYTHONPATH"] = str(project / ".verification-deps")
        if operation.startswith("wordpress:"):
            cache = home / WORDPRESS_CORE_CACHE
            cache.parent.mkdir()
            cache.symlink_to(WORDPRESS_HOME / WORDPRESS_CORE_CACHE)
        result = subprocess.run(COMMANDS[operation], cwd=project, env=env, timeout=COMMAND_TIMEOUT_SECONDS,
                                stdin=subprocess.DEVNULL, check=False)
        # Reserve 124 for timeouts and 125 for Docker launch failures.
        return result.returncode if 0 <= result.returncode < 124 else 1
    except subprocess.TimeoutExpired:
        return 124
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"Could not prepare verification workspace: {exc}", file=sys.stderr)
        return 126


class VerificationBroker(BaseHTTPRequestHandler):
    jobs = BoundedSemaphore(2)

    def do_POST(self) -> None:
        if self.path != "/verify":
            self.send_error(404)
            return
        try:
            length = int(self.headers["Content-Length"])
            operation, directory = json.loads(self.headers["X-Verification-Operation"])
            if (not 0 < length <= MAX_ARCHIVE_BYTES or not isinstance(operation, str)
                    or not isinstance(directory, str) or not valid_request(operation, directory)):
                raise ValueError("Invalid verification request.")
        except (TypeError, ValueError):
            self.send_error(400)
            return
        if not self.jobs.acquire(blocking=False):
            self.send_error(503, "Verification runner is busy")
            return
        try:
            upload_deadline = time.monotonic() + 30
            with TemporaryFile() as archive:
                while length:
                    remaining = upload_deadline - time.monotonic()
                    if remaining <= 0:
                        self.send_error(408)
                        return
                    self.connection.settimeout(remaining)
                    chunk = self.rfile.read1(min(length, 64 * 1024))
                    if not chunk:
                        self.send_error(400)
                        return
                    archive.write(chunk)
                    length -= len(chunk)
                archive.seek(0)
                result = run_container(archive, operation, directory)
            body = json.dumps(asdict(result)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except TimeoutError:
            self.send_error(408)
        finally:
            self.jobs.release()


if __name__ == "__main__":
    if sys.argv[1:] == ["broker"]:
        ThreadingHTTPServer(("0.0.0.0", 8001), VerificationBroker).serve_forever()
    elif len(sys.argv) == 4 and sys.argv[1] == "check":
        raise SystemExit(run_check(*sys.argv[2:]))
    else:
        raise SystemExit("Usage: worker.py broker | check OPERATION DIRECTORY")
