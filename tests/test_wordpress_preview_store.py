"""Optional live test using the native preview's already-installed Playground packages."""

import hashlib
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from queue import Empty, Queue

import httpx
import pytest
from app.services import wordpress


def test_saved_candle_shop_has_a_browsable_catalog(tmp_path):
    install = os.getenv("I2C_TEST_WORDPRESS_TOOLS")
    if not install:
        pytest.skip("Set I2C_TEST_WORDPRESS_TOOLS to the populated WordPress verification tools directory")
    root = tmp_path / "workspaces"
    tools = wordpress.tool_directory(root)
    tools.parent.mkdir(parents=True)
    tools.symlink_to(Path(install).resolve(), target_is_directory=True)
    run_id = "saved-preview-run"
    theme = root / run_id / "wp-content/themes/candle-shop-theme"
    (theme / "woocommerce").mkdir(parents=True)
    (theme / "style.css").write_text("/* Theme Name: Candle Shop */")
    (theme / "functions.php").write_text("<?php register_nav_menu('primary', 'Primary');")
    (theme / "index.php").write_text("<?php wp_nav_menu(['theme_location'=>'primary','fallback_cb'=>false]);")
    (theme / "page-contact.php").write_text("<main>Store contact form</main>")
    (theme / "woocommerce/archive-product.php").write_text("""<?php
$category = sanitize_title($_GET['filter_collection'] ?? '');
$args = $category ? ['category' => [$category]] : [];
foreach (wc_get_products($args) as $p) echo '<h2>' . esc_html($p->get_name()) . '</h2>';
""")
    (theme / "woocommerce/single-product.php").write_text("<?php the_title('<h1>', '</h1>');")
    def files():
        return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in theme.rglob("*") if p.is_file()}
    before = files()
    base = "http://127.0.0.1:9400"
    process = subprocess.Popen(
        [sys.executable, "-m", "app.services.wordpress_preview", run_id],
        env={**os.environ, "CODING_WORKSPACE_ROOT": str(root)},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    lines = Queue()

    def collect():
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    watcher = threading.Thread(target=collect, daemon=True)
    watcher.start()
    try:
        log = []
        while True:
            line = lines.get(timeout=120)
            assert line is not None, "".join(log)
            log.append(line)
            if "Local preview ready:" in line:
                break
        with httpx.Client(base_url=base, trust_env=False, follow_redirects=True, timeout=15) as client:
            assert "Shop</a>" in client.get("/").text
            assert client.get("/shop/").text.count("<h2>") == 4
            for season in ["spring", "summer", "autumn", "winter"]:
                page = client.get("/shop/", params={"product_cat": season})
                assert page.status_code == 200 and page.text.count("<h2>") == 1
                assert f"<h2>{season.title()} " in page.text
                image = client.get(f"/wp-content/themes/candle-shop-theme/assets/images/{season}-collection.jpg")
                assert image.status_code == 200 and image.content.startswith(b"\xff\xd8")
            assert "Store contact form" in client.get("/contact/").text
    except Empty:
        pytest.fail("Preview did not start: " + "".join(log))
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGINT)
        process.wait(timeout=15)
        watcher.join(timeout=5)
    assert files() == before
