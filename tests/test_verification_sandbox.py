from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tarfile
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryFile
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest

from app.services import verification_sandbox, verification_worker
from app.services.coding_workspace import CodingWorkspace
from app.services.verification import VerificationRunner


def test_broker_receives_only_selected_workspace(tmp_path, monkeypatch):
    root = tmp_path / "selected"
    project = root / "frontend"
    project.mkdir(parents=True)
    (project / "package.json").write_text('{"name": "workspace"}')
    (project / ".env.staging").write_text("workspace-secret")
    (project / ".env.internal").mkdir()
    (project / ".env.internal/token").write_text("nested-workspace-secret")
    (project / ".npmrc").write_text("registry-token")
    sibling = tmp_path / "other"
    sibling.mkdir()
    (sibling / "outside.txt").write_text("other-run-data")
    (project / "outside").symlink_to(sibling, target_is_directory=True)
    (project / "node_modules/.bin").mkdir(parents=True)
    (project / "node_modules/local-tool").write_text("tool")
    (project / "node_modules/.bin/tool").symlink_to("../local-tool")
    (project / "node_modules/.bin/escape").symlink_to("../../../..")
    os.mkfifo(project / "pipe")

    observed = []
    token_file = tmp_path / "broker-token"
    monkeypatch.setenv(verification_worker.BROKER_TOKEN_ENV, str(token_file))
    token = verification_worker._provision_broker_token()
    engine = verification_worker.DockerEngine("/docker", "unix:///var/run/docker.sock", "sha256:" + "a" * 64)

    def fake_engine(socket_host):
        assert socket_host == verification_worker.BROKER_DOCKER_HOST
        return engine

    def fake_run(snapshot, operation, directory, *, engine):
        assert engine.host == verification_worker.BROKER_DOCKER_HOST
        with tarfile.open(fileobj=snapshot) as archive:
            observed.append((operation, directory, sorted(archive.getnames())))
            assert archive.getmember("frontend/node_modules/.bin/tool").linkname == "../local-tool"
        return verification_worker.CommandResult(0, "ok")

    monkeypatch.setattr(verification_worker, "ready_docker_engine", fake_engine)
    monkeypatch.setattr(verification_worker, "run_container", fake_run)
    with verification_worker.BrokerServer(("127.0.0.1", 0), token) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            monkeypatch.setenv("IDEA_TO_CODE_VERIFICATION_BROKER", url)
            assert verification_sandbox.runner_available()
            assert httpx.get(f"{url}/ready", trust_env=False).status_code == 401
            assert httpx.post(f"{url}/verify", content=b"untouched", trust_env=False).status_code == 401
            result = verification_sandbox.run_isolated(root, project, "npm:test")
        finally:
            server.shutdown()
            worker.join()
    assert result == verification_worker.CommandResult(0, "ok")
    assert observed == [("npm:test", "frontend", [
        "frontend", "frontend/node_modules", "frontend/node_modules/.bin",
        "frontend/node_modules/.bin/tool", "frontend/node_modules/local-tool", "frontend/package.json",
    ])]


def test_container_command_is_offline_unprivileged_and_has_no_host_mounts():
    command = verification_worker.container_command("/docker", "fixture", "verifier:fixture", "pytest", "backend")
    flags = dict(pairwise(command[2:]))
    assert flags["--network"] == "none"
    assert flags["--user"] == "65532:65532"
    assert flags["--cap-drop"] == "ALL"
    assert flags["--security-opt"] == "no-new-privileges:true"
    assert flags["--log-driver"] == "none"
    assert flags["--memory"] == flags["--memory-swap"] == "768m"
    assert {"--memory", "--cpus", "--pids-limit", "--read-only", "--tmpfs", "--rm"} <= set(command)
    assert {"-v", "--volume", "--mount", "--privileged", "-e", "--env", "--env-file"}.isdisjoint(command)
    assert not verification_worker.valid_request("npm:preinstall", ".")
    assert not verification_worker.valid_request("pytest", "../other-run")


@pytest.mark.parametrize("blueprint", ["blueprint", "commerce"])
def test_wordpress_verification_uses_its_own_bounded_memory_and_launcher(blueprint):
    operation = f"wordpress:{blueprint}"
    command = verification_worker.container_command("/docker", "fixture", "verifier:fixture", operation, ".")
    flags = dict(pairwise(command[2:]))

    assert flags["--memory"] == flags["--memory-swap"] == "2048m"
    assert flags["--network"] == "none"
    assert "--read-only" in command
    assert verification_worker.COMMANDS[operation] == (
        "node", "--experimental-wasm-jspi", "/opt/wordpress/verify.mjs", f"{blueprint}.json",
    )


def test_worker_streams_a_bounded_tail_and_stops_at_deadline(monkeypatch):
    with TemporaryFile() as archive:
        result = verification_worker._stream_process(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 1000000 + 'last line')"],
            archive,
        )
        assert result.exit_code == 0
        assert len(result.output) == verification_worker.MAX_OUTPUT_BYTES
        assert result.output.endswith("last line")
        monkeypatch.setattr(verification_worker, "CONTAINER_TIMEOUT_SECONDS", 0.3)
        result = verification_worker._stream_process(
            [sys.executable, "-c", "import time; time.sleep(10)"], archive,
        )
        assert result.exit_code == 124


def test_missing_docker_blocks_and_never_executes_on_the_api_host(tmp_path, monkeypatch):
    monkeypatch.delenv("IDEA_TO_CODE_VERIFICATION_BROKER", raising=False)
    monkeypatch.setattr(verification_worker.shutil, "which", lambda _: None)
    workspace = CodingWorkspace("isolated-fixture", tmp_path / "workspaces")
    (workspace.path / "package.json").write_text(json.dumps({
        "scripts": {"test": "node -e 'require(\"fs\").writeFileSync(\"host-executed\", \"test\")'"},
    }))

    report = VerificationRunner().run(workspace)

    assert report["status"] == "blocked"
    check = next(item for item in report["checks"] if item["kind"] == "test")
    assert "Docker" in check["summary"]
    assert not (workspace.path / "host-executed").exists()


def test_broker_generates_a_private_persistent_token(tmp_path, monkeypatch):
    token_file = tmp_path / "credentials" / "token"
    monkeypatch.setenv(verification_worker.BROKER_TOKEN_ENV, str(token_file))

    token = verification_worker._provision_broker_token()

    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert verification_worker._provision_broker_token() == token
    monkeypatch.setenv(verification_worker.BROKER_TOKEN_ENV, str(tmp_path / "other-deployment" / "token"))
    assert verification_worker._provision_broker_token() != token


def test_broker_without_token_or_engine_reports_not_ready(tmp_path, monkeypatch):
    token_file = tmp_path / "broker-token"
    token = "t" * 43
    monkeypatch.setenv(verification_worker.BROKER_TOKEN_ENV, str(token_file))

    def no_engine(_host):
        raise verification_worker.RunnerUnavailable("The fixture engine is unavailable.")

    monkeypatch.setattr(verification_worker, "ready_docker_engine", no_engine)
    with verification_worker.BrokerServer(("127.0.0.1", 0), token) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            monkeypatch.setenv("IDEA_TO_CODE_VERIFICATION_BROKER", f"http://127.0.0.1:{server.server_port}")
            assert "token is unavailable" in verification_sandbox.runner_readiness()
            token_file.write_text("x" * 43, encoding="ascii")
            assert "Authentication" in verification_sandbox.runner_readiness()
            token_file.write_text(token, encoding="ascii")
            assert verification_sandbox.runner_readiness() == "The fixture engine is unavailable."
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("remote", ["ssh://example.invalid", "tcp://127.0.0.1:2375"])
def test_native_verification_rejects_remote_docker_before_snapshot(tmp_path, monkeypatch, remote):
    monkeypatch.delenv("IDEA_TO_CODE_VERIFICATION_BROKER", raising=False)
    monkeypatch.setattr(verification_worker.shutil, "which", lambda _: "/docker")
    inspected = []

    def fake_output(command, *, resolve_context=False):
        inspected.append((command[1:3], resolve_context))
        return remote

    monkeypatch.setattr(verification_worker, "_docker_output", fake_output)
    monkeypatch.setattr(verification_sandbox, "snapshot_workspace", lambda *_args: pytest.fail("Snapshot must not be sent"))

    assert "local Unix-socket" in verification_sandbox.run_isolated(tmp_path, tmp_path, "pytest").blocked
    assert inspected == [(["context", "inspect"], True)]


def test_native_job_is_pinned_to_resolved_local_socket_and_image(tmp_path, monkeypatch):
    monkeypatch.delenv("IDEA_TO_CODE_VERIFICATION_BROKER", raising=False)
    monkeypatch.setattr(verification_worker.shutil, "which", lambda _: "/docker")
    socket_path = tmp_path / "docker.sock"
    monkeypatch.setattr(Path, "is_socket", lambda path: path == socket_path)
    endpoint = f"unix://{socket_path}"
    image_id = "sha256:" + "e" * 64
    commands = []

    def fake_output(command, *, resolve_context=False):
        commands.append(command)
        return endpoint if resolve_context else image_id

    def fake_process(command, _archive):
        commands.append(command)
        return verification_worker.CommandResult(0, "ok")

    monkeypatch.setattr(verification_worker, "_docker_output", fake_output)
    monkeypatch.setattr(verification_worker, "_stream_process", fake_process)
    result = verification_sandbox.run_isolated(tmp_path, tmp_path, "pytest")

    assert result == verification_worker.CommandResult(0, "ok")
    assert commands[1][:5] == ["/docker", "--host", endpoint, "image", "inspect"]
    assert commands[2][:4] == ["/docker", "--host", endpoint, "run"]
    assert image_id in commands[2]


def test_command_discovery_refuses_a_symlinked_manifest(tmp_path, monkeypatch):
    outside = tmp_path / "other-package.json"
    outside.write_text('{"scripts":{"test":"node --test"}}')
    workspace = CodingWorkspace("linked-fixture", tmp_path / "workspaces")
    (workspace.path / "package.json").symlink_to(outside)
    monkeypatch.setattr("app.services.verification.run_isolated", lambda *args: pytest.fail("Ran linked package.json"))

    report = VerificationRunner().run(workspace)

    assert report["status"] == "failed"
    assert len(report["checks"]) == 1
    assert report["checks"][0]["kind"] == "security"
    assert report["checks"][0]["status"] == "failed"
    assert "package.json" in report["checks"][0]["summary"]


def test_container_entrypoint_omits_host_credentials_and_maps_test_exit_codes(tmp_path, monkeypatch):
    archive_contents = BytesIO()
    with tarfile.open(fileobj=archive_contents, mode="w"):
        pass
    archive_contents.seek(0)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=archive_contents))
    monkeypatch.setattr(verification_worker, "JOB_SCRATCH", tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-forwarded")
    monkeypatch.setenv("JIRA_API_TOKEN", "must-not-be-forwarded")

    def test_exit(command, **kwargs):
        assert command[:3] == ("python", "-I", "-c")
        assert "pytest.main" in command[3]
        assert kwargs["cwd"] == tmp_path / "workspace"
        assert {"OPENAI_API_KEY", "JIRA_API_TOKEN"}.isdisjoint(kwargs["env"])
        return SimpleNamespace(returncode=126)

    monkeypatch.setattr(verification_worker.subprocess, "run", test_exit)
    # The wrapper reserves 126 for infrastructure problems, including extraction failures.
    assert verification_worker.run_check("pytest", ".") == 1
    second_job = tmp_path / "second-job"
    second_job.mkdir()
    monkeypatch.setattr(verification_worker, "JOB_SCRATCH", second_job)
    archive_contents.seek(0)
    assert verification_worker.run_check("pytest", "missing") == 126


def test_worker_pytest_uses_workspace_dependencies_after_loading_pytest(tmp_path):
    dependencies = tmp_path / ".verification-deps"
    dependencies.mkdir()
    (dependencies / "fixture_dependency.py").write_text("ANSWER = 42\n", encoding="utf-8")
    (dependencies / "pytest.py").write_text("raise RuntimeError('shadowed pytest')\n", encoding="utf-8")
    (tmp_path / "test_dependency.py").write_text(
        "from fixture_dependency import ANSWER\n\ndef test_answer():\n    assert ANSWER == 42\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, *verification_worker.COMMANDS["pytest"][1:]],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
