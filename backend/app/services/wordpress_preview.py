"""Start a disposable local storefront for an existing generated WordPress theme."""

import argparse
import os
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import httpx

from app.services import wordpress
from app.services.acceptance_evidence import LOCAL_PREVIEW_ID
from app.services.coding_workspace import CodingWorkspace
from app.services.verification_snapshot import capture_verification_snapshot

PREVIEW_URL = "http://127.0.0.1:9400/"


def probe(run_id: str, themes: list[str], workspace_digest: str) -> dict[str, str]:
    """Check the actual homepage without accepting redirects or a caller-provided URL."""
    try:
        with (
            httpx.Client(trust_env=False, timeout=8) as client,
            client.stream("GET", PREVIEW_URL) as response,
        ):
            theme = response.headers.get("x-i2c-theme", "")
            if (response.status_code == 200 and response.headers.get("x-i2c-run") == run_id
                    and response.headers.get("x-i2c-workspace-digest") == workspace_digest
                    and theme in themes and response.headers.get("content-type", "").split(";")[0] == "text/html"
                    and any(chunk.strip() for chunk in response.iter_bytes())):
                return {"url": PREVIEW_URL, "theme": theme, "verified_at": datetime.now(UTC).isoformat(),
                        "check_id": LOCAL_PREVIEW_ID, "workspace_digest": workspace_digest}
    except httpx.HTTPError as exc:
        raise ValueError("Start the preview in its own terminal, wait for the URL, then verify again.") from exc
    raise ValueError("Port 9400 did not return the home page for this verified workspace. Restart the preview for the saved run.")


def launch(run_id: str) -> int:
    workspace = CodingWorkspace(run_id)
    with capture_verification_snapshot(workspace) as snapshot, tempfile.TemporaryDirectory(prefix="i2c-preview-") as tmp:
        if snapshot.security_findings:
            raise ValueError("Workspace security scan failed. Remove the reported workspace credentials or links before preview.")
        themes = wordpress.theme_directories(snapshot.path)
        if len(themes) != 1:
            raise ValueError(f"Expected one saved WordPress theme for this run, found {len(themes)}.")
        tools = wordpress.tool_directory(workspace.root)
        if not wordpress.playground_cli(workspace.root).is_file():
            raise ValueError(f"Install the preview tool with npm install --ignore-scripts --prefix {tools} {wordpress.PLAYGROUND_PACKAGE}.")
        node = shutil.which("node")
        if not node:
            raise ValueError("Start this command in the terminal with Node 24 available.")
        core = wordpress.wordpress_core_package(tools)
        shop = wordpress.woocommerce_package(tools) if wordpress.needs_woocommerce(themes) else None
        theme_zip, = wordpress.bundle_themes(themes, Path(tmp))
        command = [node, "--experimental-wasm-jspi", str(Path(__file__).with_name("wordpress_preview.cjs")),
                   str(tools), str(core), str(Path(tmp) / theme_zip), themes[0].name, run_id, str(shop or ""), PREVIEW_URL,
                   snapshot.digest]
        print(f"Starting WordPress for {themes[0].name}…", flush=True)
        return subprocess.run(command, cwd=tmp, check=False, env={"PATH": os.environ["PATH"], "HOME": tmp}).returncode


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    args = parser.parse_args()
    try:
        raise SystemExit(launch(args.run_id))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        parser.exit(0)


if __name__ == "__main__":
    main()
