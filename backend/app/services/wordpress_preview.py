"""Start a disposable local storefront for an existing generated WordPress theme."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import httpx

from app.config import settings
from app.services import wordpress

PREVIEW_URL = "http://127.0.0.1:9400/"


def probe(run_id: str, themes: list[str]) -> dict[str, str]:
    """Check the actual homepage without accepting redirects or a caller-provided URL."""
    try:
        with (
            httpx.Client(trust_env=False, timeout=8) as client,
            client.stream("GET", PREVIEW_URL) as response,
        ):
            theme = response.headers.get("x-i2c-theme", "")
            if (response.status_code == 200 and response.headers.get("x-i2c-run") == run_id
                    and theme in themes and response.headers.get("content-type", "").split(";")[0] == "text/html"
                    and any(chunk.strip() for chunk in response.iter_bytes())):
                return {"url": PREVIEW_URL, "theme": theme, "verified_at": datetime.now(UTC).isoformat()}
    except httpx.HTTPError as exc:
        raise ValueError("Start the preview in its own terminal, wait for the URL, then verify again.") from exc
    raise ValueError("Port 9400 did not return the home page for this run and theme.")


def launch(run_id: str) -> int:
    root = Path(settings.coding_workspace_root).expanduser().resolve()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", run_id):
        raise ValueError("Invalid run ID.")
    themes = wordpress.theme_directories(root / run_id)
    if len(themes) != 1:
        raise ValueError(f"Expected one saved WordPress theme for this run, found {len(themes)}.")
    tools = wordpress.tool_directory(root)
    # The verifier's pinned CLI caches custom release URLs by the first eight SHA-1 digits.
    cache_key = hashlib.sha1(wordpress.WORDPRESS_RELEASE.encode(), usedforsecurity=False).hexdigest()[:8]
    core = tools / ".wordpress-playground" / f"custom-{cache_key}.zip"
    if not wordpress.playground_cli(root).is_file() or not core.is_file():
        raise ValueError("Install the WordPress verification tool and run the theme smoke test first.")
    node = shutil.which("node")
    if not node:
        raise ValueError("Start this command in the terminal with Node 24 available.")
    shop = wordpress.woocommerce_package(tools) if wordpress.needs_woocommerce(themes) else None
    with tempfile.TemporaryDirectory(prefix="i2c-preview-") as tmp:
        theme_zip, = wordpress.bundle_themes(themes, Path(tmp))
        command = [node, "--experimental-wasm-jspi", str(Path(__file__).with_name("wordpress_preview.cjs")),
                   str(tools), str(core), str(Path(tmp) / theme_zip), themes[0].name, run_id, str(shop or ""), PREVIEW_URL]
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
