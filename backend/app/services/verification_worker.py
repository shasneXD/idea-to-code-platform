"""Run fixed checks inside short-lived containers and broker them for Compose."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import uuid
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryFile
from threading import BoundedSemaphore
from typing import BinaryIO
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

MAX_ARCHIVE_BYTES = 192 * 1024 * 1024
MAX_OUTPUT_BYTES = 8_192
COMMAND_TIMEOUT_SECONDS = 120
CONTAINER_TIMEOUT_SECONDS = COMMAND_TIMEOUT_SECONDS + 20
DEFAULT_IMAGE = "idea-to-code-verification:local"
BROKER_TOKEN_ENV = "IDEA_TO_CODE_VERIFICATION_TOKEN_FILE"
DEFAULT_TOKEN_FILE = "/run/idea-to-code-verification/token"
BROKER_DOCKER_HOST = "unix:///var/run/docker.sock"
DOCKER_READINESS_TIMEOUT = 4
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43,128}")
JOB_SCRATCH = Path("/scratch")
WORDPRESS_HOME = Path("/opt/wordpress")
WORDPRESS_CORE_CACHE = Path(".wordpress-playground/custom-3c939f69.zip")
COMMANDS = {
    **{f"npm:{name}": ("npm", "run", name)
       for name in ("test", "lint", "typecheck", "type-check", "type-checks", "build")},
    # Load the installed pytest before exposing workspace modules and dependencies.
    "pytest": ("python", "-I", "-c",
               "import sys, pytest; sys.path[:0] = ['.', '.verification-deps']; raise SystemExit(pytest.main(['-q']))"),
    "ruff": ("python", "-I", "-m", "ruff", "check", "."),
    **{f"wordpress:{name}": ("node", "--experimental-wasm-jspi", "/opt/wordpress/verify.mjs", f"{name}.json")
       for name in ("blueprint", "commerce")},
}


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None = None
    output: str = ""
    blocked: str | None = None


class RunnerUnavailable(RuntimeError):
    """A safe explanation for an unavailable verification engine."""


@dataclass(frozen=True)
class DockerEngine:
    binary: str
    host: str
    image: str


def _docker_env(*, resolve_context: bool = False) -> dict[str, str]:
    keys = {"PATH", "HOME", "DOCKER_CONFIG", "XDG_CONFIG_HOME"}
    if resolve_context:
        keys.update(("DOCKER_HOST", "DOCKER_CONTEXT"))
    return {key: os.environ[key] for key in keys if key in os.environ}


def _docker_output(command: list[str], *, resolve_context: bool = False) -> str:
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=_docker_env(resolve_context=resolve_context), timeout=DOCKER_READINESS_TIMEOUT,
        check=True, text=True, errors="replace",
    )
    return result.stdout.strip()


def ready_docker_engine(socket_host: str | None = None) -> DockerEngine:
    docker = shutil.which("docker")
    if not docker:
        raise RunnerUnavailable("Docker is required for isolated verification.")
    if socket_host is None:
        # Context inspection reads local CLI configuration without connecting to a daemon.
        try:
            socket_host = _docker_output(
                [docker, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                resolve_context=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RunnerUnavailable("Could not resolve the active Docker context.") from exc
    try:
        endpoint = urlsplit(socket_host)
        if (endpoint.scheme != "unix" or endpoint.netloc or endpoint.query or endpoint.fragment
                or not endpoint.path.startswith("/") or not Path(endpoint.path).is_socket()):
            raise ValueError
    except (OSError, ValueError) as exc:
        raise RunnerUnavailable("Select an available local Unix-socket Docker context for verification.") from exc
    image = os.getenv("IDEA_TO_CODE_VERIFICATION_IMAGE", DEFAULT_IMAGE)
    if not image or image.startswith("-") or any(character.isspace() for character in image):
        raise RunnerUnavailable("The configured verification image name is invalid.")
    try:
        inspected_image = _docker_output([docker, "--host", socket_host, "image", "inspect", "--format", "{{.Id}}", image])
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerUnavailable("The local Docker engine or verifier image is unavailable. Start Docker and build the verifier image.") from exc
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", inspected_image):
        raise RunnerUnavailable("Could not identify the built local verification image.")
    return DockerEngine(docker, socket_host, inspected_image)


def _token_file() -> Path:
    return Path(os.getenv(BROKER_TOKEN_ENV, DEFAULT_TOKEN_FILE))


def load_broker_token() -> str:
    try:
        descriptor = os.open(_token_file(), os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(descriptor, encoding="ascii") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise RunnerUnavailable("The verification broker token must be stored in a regular file.")
            token = file.read(130).strip()
    except (OSError, UnicodeError) as exc:
        raise RunnerUnavailable("The verification broker token is unavailable.") from exc
    if not _TOKEN_PATTERN.fullmatch(token):
        raise RunnerUnavailable("The verification broker token is invalid.")
    return token


def _provision_broker_token() -> str:
    path = _token_file()
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent) as staged:
            staged.write(secrets.token_urlsafe(32).encode("ascii"))
            staged.flush()
            os.fsync(staged.fileno())
            try:
                os.link(staged.name, path)
            except FileExistsError:
                pass
    return load_broker_token()


def valid_request(operation: str, directory: str) -> bool:
    path = PurePosixPath(directory)
    return (operation in COMMANDS and 0 < len(directory) <= 512 and not path.is_absolute()
            and ".." not in path.parts and "\\" not in directory and "\x00" not in directory
            and (not operation.startswith("wordpress:") or directory == "."))


def container_command(
    docker: str, name: str, image: str, operation: str, directory: str, *, host: str | None = None,
) -> list[str]:
    memory = "2048m" if operation.startswith("wordpress:") else "768m"
    return [
        docker, *(("--host", host) if host else ()), "run", "--rm", "--init", "--pull=never",
        "--interactive", "--name", name,
        "--label", "com.idea-to-code.verification=1", "--log-driver", "none",
        "--network", "none", "--user", "65532:65532", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--read-only",
        "--pids-limit", "128", "--memory", memory, "--memory-swap", memory, "--cpus", "1.0",
        "--ulimit", "nofile=1024:1024", "--ulimit", "core=0:0",
        "--tmpfs", "/scratch:rw,exec,nosuid,nodev,size=384m,mode=1777",
        "--entrypoint", "/usr/local/bin/python", image, "/opt/verification/worker.py",
        "check", operation, directory,
    ]


def _stream_process(command: list[str], archive: BinaryIO) -> CommandResult:
    deadline = time.monotonic() + CONTAINER_TIMEOUT_SECONDS
    tail = bytearray()
    with subprocess.Popen(command, stdin=archive, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=_docker_env()) as process:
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


def run_container(
    archive: BinaryIO, operation: str, directory: str, *, engine: DockerEngine | None = None,
) -> CommandResult:
    if not valid_request(operation, directory):
        return CommandResult(blocked="Invalid verification operation or project directory.")
    name = f"i2c-verification-{uuid.uuid4().hex}"
    try:
        engine = engine or ready_docker_engine()
        command = container_command(engine.binary, name, engine.image, operation, directory, host=engine.host)
        result = _stream_process(command, archive)
    except RunnerUnavailable as exc:
        return CommandResult(blocked=str(exc))
    except OSError:
        return CommandResult(blocked="Could not start isolated verification.")
    if result.exit_code == 124:
        try:
            subprocess.run([engine.binary, "--host", engine.host, "rm", "--force", name], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_docker_env(),
                           timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if result.exit_code == 125:
        return CommandResult(blocked=(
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


class BrokerServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], token: str) -> None:
        self.broker_token = f"Bearer {token}".encode("ascii")
        self.jobs = BoundedSemaphore(2)
        self.connections = BoundedSemaphore(8)
        super().__init__(address, VerificationBroker)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def process_request(self, request, client_address) -> None:
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, _request, _client_address) -> None:
        # Never put request URLs, headers, bodies, or tracebacks into broker logs.
        print("Verification broker request did not complete.", file=sys.stderr)


class VerificationBroker(BaseHTTPRequestHandler):
    server: BrokerServer

    def log_message(self, _format, *_args) -> None:
        pass

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authenticated(self) -> bool:
        headers = self.headers.get_all("Authorization", [])
        if len(headers) == 1 and hmac.compare_digest(headers[0].encode("latin-1"), self.server.broker_token):
            return True
        self.send_error(401)
        return False

    def do_GET(self) -> None:
        if self.path != "/ready":
            self.send_error(404)
            return
        if not self._authenticated():
            return
        try:
            ready_docker_engine(BROKER_DOCKER_HOST)
        except RunnerUnavailable as exc:
            self._send_json(503, {"status": "blocked", "detail": str(exc)})
            return
        self._send_json(200, {"status": "ready"})

    def do_POST(self) -> None:
        if self.path != "/verify":
            self.send_error(404)
            return
        if not self._authenticated():
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            routes = self.headers.get_all("X-Verification-Operation", [])
            if len(lengths) != 1 or len(routes) != 1 or self.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid verification request headers.")
            length = int(lengths[0])
            route = json.loads(routes[0])
            if (not 0 < length <= MAX_ARCHIVE_BYTES or not isinstance(route, list) or len(route) != 2
                    or not all(isinstance(item, str) for item in route) or not valid_request(*route)):
                raise ValueError("Invalid verification request.")
        except (TypeError, ValueError):
            self.send_error(400)
            return
        if not self.server.jobs.acquire(blocking=False):
            self._send_json(503, asdict(CommandResult(blocked="The isolated verification runner is busy. Try again shortly.")))
            return
        try:
            try:
                engine = ready_docker_engine(BROKER_DOCKER_HOST)
            except RunnerUnavailable as exc:
                self._send_json(503, asdict(CommandResult(blocked=str(exc))))
                return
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
                result = run_container(archive, *route, engine=engine)
            self._send_json(200, asdict(result))
        except TimeoutError:
            self.send_error(408)
        finally:
            self.server.jobs.release()


def broker_healthcheck() -> bool:
    try:
        request = Request("http://127.0.0.1:8001/ready", headers={"Authorization": f"Bearer {load_broker_token()}"})
        with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
            return response.status == 200
    except (RunnerUnavailable, URLError, OSError):
        return False


if __name__ == "__main__":
    if sys.argv[1:] == ["broker"]:
        try:
            token = _provision_broker_token()
        except (RunnerUnavailable, OSError):
            raise SystemExit("The verification broker could not provision its private token.") from None
        BrokerServer(("0.0.0.0", 8001), token).serve_forever()
    elif sys.argv[1:] == ["ready"]:
        raise SystemExit(0 if broker_healthcheck() else 1)
    elif len(sys.argv) == 4 and sys.argv[1] == "check":
        raise SystemExit(run_check(*sys.argv[2:]))
    else:
        raise SystemExit("Usage: worker.py broker | ready | check OPERATION DIRECTORY")
