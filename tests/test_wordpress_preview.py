from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from fastapi.testclient import TestClient

from app import main
from app.services import wordpress, wordpress_preview
from app.services.coding_workspace import CodingWorkspace
from app.services.verification_snapshot import capture_verification_snapshot


def test_preview_checks_identity_and_persists_local_evidence(tmp_path, monkeypatch):
    run_id = "saved-preview-run"
    slug = "candle-shop-theme"
    root = tmp_path / "workspaces"
    (root / run_id / "wp-content/themes" / slug).mkdir(parents=True)
    monkeypatch.setattr(main.settings, "coding_workspace_root", str(root))
    monkeypatch.setattr(main.settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(main.settings, "checkpoint_sqlite_path", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.delenv("IDEA_TO_CODE_COMPOSE", raising=False)
    with capture_verification_snapshot(CodingWorkspace(run_id, root)) as captured:
        digest = captured.digest
    identity = {"X-I2C-Run": "another-run", "X-I2C-Theme": slug}

    class Preview(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=UTF-8")
            for name, value in identity.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b"<main>Candle Shop</main>")

    rows = [{"jira_task_key": "STORE-1", "criterion": "WordPress accessible on hosted preview link",
             "evidence_paths": [], "explanation": "Hosted link required.", "status": "unclear"}]
    checks = [{"name": wordpress.CHECK_NAME, "status": "passed"}]
    base = f"/api/runs/{run_id}"
    with ThreadingHTTPServer(("127.0.0.1", 0), Preview) as server:
        monkeypatch.setattr(wordpress_preview, "PREVIEW_URL", f"http://127.0.0.1:{server.server_port}/")
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with TestClient(main.app) as client:
                main.graph.update_state(main._thread_config(run_id), {
                    "run_id": run_id, "status": "completed", "current_stage": "verification",
                    "verification_results": {"status": "needs_human", "workspace_digest": digest}, "acceptance_criteria_results": rows,
                    "test_results": {"status": "passed", "checks": checks, "workspace_digest": digest}, "retry_counts": {"verification": 2},
                }, as_node="verify_generated_code")
                assert client.get(base).json()["wordpress_setup"]["local_preview_available"]
                route = base + "/verification/local-preview"
                assert client.post(route).status_code == 409
                identity["X-I2C-Run"] = run_id
                identity["X-I2C-Theme"] = "inactive-theme"
                assert client.post(route).status_code == 409
                identity["X-I2C-Theme"] = slug
                identity["X-I2C-Workspace-Digest"] = "different-snapshot"
                assert client.post(route).status_code == 409
                identity["X-I2C-Workspace-Digest"] = digest
                response = client.post(route)
                assert response.status_code == 200, response.text
                proof = response.json()["verification_results"]["local_preview"]
                assert proof["theme"] == slug
                assert proof["workspace_digest"] == digest
                assert proof["verified_at"] and proof["url"] == wordpress_preview.PREVIEW_URL
        finally:
            server.shutdown()
            thread.join()
    with TestClient(main.app) as restarted:
        state = restarted.get(base).json()
        assert state["verification_results"]["local_preview"] == proof
        assert state["verification_results"]["status"] == "needs_human"
        assert state["retry_counts"] == {"verification": 2}
        assert state["acceptance_criteria_results"] == rows
