from __future__ import annotations

import json
import os
import sys
import tarfile
from http.server import ThreadingHTTPServer
from io import BytesIO
from itertools import pairwise
from tempfile import TemporaryFile
from threading import Thread
from types import SimpleNamespace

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

    def fake_run(snapshot, operation, directory):
        with tarfile.open(fileobj=snapshot) as archive:
            observed.append((operation, directory, sorted(archive.getnames())))
            assert archive.getmember("frontend/node_modules/.bin/tool").linkname == "../local-tool"
        return verification_worker.CommandResult(0, "ok")

    monkeypatch.setattr(verification_worker, "run_container", fake_run)
    with ThreadingHTTPServer(("127.0.0.1", 0), verification_worker.VerificationBroker) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            monkeypatch.setenv("IDEA_TO_CODE_VERIFICATION_BROKER", f"http://127.0.0.1:{server.server_port}")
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
    assert {"--memory", "--cpus", "--pids-limit", "--read-only", "--tmpfs", "--rm"} <= set(command)
    assert {"-v", "--volume", "--mount", "--privileged", "-e", "--env", "--env-file"}.isdisjoint(command)
    assert not verification_worker.valid_request("npm:preinstall", ".")
    assert not verification_worker.valid_request("pytest", "../other-run")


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
    monkeypatch.setattr(verification_sandbox.shutil, "which", lambda _: None)
    workspace = CodingWorkspace("isolated-fixture", tmp_path / "workspaces")
    (workspace.path / "package.json").write_text(json.dumps({
        "scripts": {"test": "node -e 'require(\"fs\").writeFileSync(\"host-executed\", \"test\")'"},
    }))

    report = VerificationRunner().run(workspace)

    assert report["status"] == "blocked"
    check = next(item for item in report["checks"] if item["kind"] == "test")
    assert "Docker" in check["summary"]
    assert not (workspace.path / "host-executed").exists()


def test_command_discovery_refuses_a_symlinked_manifest(tmp_path, monkeypatch):
    outside = tmp_path / "other-package.json"
    outside.write_text('{"scripts":{"test":"node --test"}}')
    workspace = CodingWorkspace("linked-fixture", tmp_path / "workspaces")
    (workspace.path / "package.json").symlink_to(outside)
    monkeypatch.setattr("app.services.verification.run_isolated", lambda *args: pytest.fail("Ran linked package.json"))

    report = VerificationRunner().run(workspace)

    assert report["status"] == "failed"
    assert any(check["name"].endswith("package manifest") and check["status"] == "failed"
               for check in report["checks"])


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
