"""Verify generated themes in a disposable WordPress Playground installation."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from app.services.coding_workspace import EXCLUDED_DIRS, EXCLUDED_NAMES

PLAYGROUND_PACKAGE = "@wp-playground/cli@3.1.65"
WORDPRESS_RELEASE = "https://wordpress.org/wordpress-7.1.5.zip"
WORDPRESS_SHA256 = "cd44160a3fcce179fe170331132fcfc05e84e2f9284e2aad38df2aea6edaeab1"
WOOCOMMERCE_VERSION = "11.3.1"
WOOCOMMERCE_SHA256 = "1502600c738840f7f9ebfa2f11e1aaff087221a5fc5a2006c51be2d874ae2a09"
CHECK_NAME = "WordPress theme smoke test"
COMMERCE_CHECK = "WooCommerce cart totals and order stock"


def theme_directories(root: Path) -> list[Path]:
    themes = root / "wp-content" / "themes"
    if any(p.is_symlink() for p in (root, themes.parent, themes)):
        return []
    if themes.is_dir():
        return sorted(p for p in themes.iterdir() if not p.name.startswith(".") and not p.is_symlink() and p.is_dir())
    # Also support a repository whose root is the theme itself.
    style = root / "style.css"
    if style.is_file() and not style.is_symlink():
        with style.open("rb") as stream:
            if re.search(rb"^[ \t/*#@]*Theme Name:[^\r\n]*\S", stream.read(8192), re.IGNORECASE | re.MULTILINE):
                return [root]
    return []


def tool_directory(workspace_root: Path) -> Path:
    return workspace_root.parent / "tools" / "wordpress"


def playground_cli(workspace_root: Path) -> Path:
    return tool_directory(workspace_root) / "node_modules" / ".bin" / "wp-playground-cli"


def needs_woocommerce(themes: list[Path]) -> bool:
    for theme in themes:
        overrides = theme / "woocommerce"
        if overrides.is_dir() and not overrides.is_symlink():
            return True
        for name in ("functions.php", "front-page.php"):
            file = theme / name
            if file.is_file() and not file.is_symlink():
                with file.open("rb") as stream:
                    if re.search(rb"""add_theme_support\s*\(\s*['"]woocommerce['"]|\bwc_get_page_permalink\s*\(""", stream.read(131072)):
                        return True
    return False


def woocommerce_package(tools: Path) -> Path:
    """Keep a verified copy outside generated workspaces; publish only complete downloads."""
    package = tools / f"woocommerce.{WOOCOMMERCE_VERSION}.zip"
    return _verified_package(package, f"https://downloads.wordpress.org/plugin/{package.name}",
                             WOOCOMMERCE_SHA256, f"WooCommerce {WOOCOMMERCE_VERSION}", 32)


def wordpress_core_package(tools: Path) -> Path:
    # Use the same custom-release cache name as Playground and the verification image.
    cache_key = hashlib.sha1(WORDPRESS_RELEASE.encode(), usedforsecurity=False).hexdigest()[:8]
    package = tools / ".wordpress-playground" / f"custom-{cache_key}.zip"
    return _verified_package(package, WORDPRESS_RELEASE, WORDPRESS_SHA256, "WordPress core", 64)


def _verified_package(package: Path, url: str, sha256: str, name: str, limit_mib: int) -> Path:
    if package.is_file():
        with package.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == sha256:
                return package
    package.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=package.parent) as staging:
        download = Path(staging) / package.name
        digest = hashlib.sha256()
        try:
            with urlopen(url, timeout=45) as response, download.open("wb") as stream:
                while chunk := response.read(128 * 1024):
                    stream.write(chunk)
                    if stream.tell() > limit_mib * 1024 * 1024:
                        raise ValueError(f"{name} package exceeds the download limit.")
                    digest.update(chunk)
        except (URLError, TimeoutError) as exc:
            raise OSError(f"Could not download {name}: {exc}") from exc
        if digest.hexdigest() != sha256:
            raise ValueError(f"Downloaded {name} package did not match the pinned SHA-256.")
        download.replace(package)
    return package


def bundle_themes(themes: list[Path], scratch: Path) -> list[str]:
    """Package only the generated theme files for the isolated runtime."""
    archives = []
    size = 0
    count = 0
    for index, theme in enumerate(themes):
        archive = f"theme-{index}.zip"
        with zipfile.ZipFile(scratch / archive, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as bundle:
            for current, directories, filenames in os.walk(theme, followlinks=False):
                parent = Path(current)
                directories[:] = sorted(n for n in directories if n not in (EXCLUDED_DIRS - {"build", "dist"})
                                         and not n.startswith(".") and not (parent / n).is_symlink())
                for name in sorted(filenames):
                    path = parent / name
                    if name.startswith(".") or name in EXCLUDED_NAMES or path.is_symlink() or not path.is_file():
                        continue
                    count += 1
                    size += path.stat().st_size
                    if count > 2000 or size > 32 * 1024 * 1024:
                        raise ValueError("The theme exceeds the smoke test limit of 2000 files or 32 MiB.")
                    bundle.write(path, theme.name + "/" + path.relative_to(theme).as_posix())
        archives.append(archive)
    return archives


def prepare_blueprint(themes: list[Path], scratch: Path, *, woocommerce_zip: Path | None = None) -> Path:
    """Bundle regular theme files. Playground receives no host directory mounts."""
    steps = [{"step": "defineWpConfigConsts", "consts": {"WP_DISABLE_FATAL_ERROR_HANDLER": True}}]
    if woocommerce_zip:
        shutil.copyfile(woocommerce_zip, scratch / "woocommerce.zip")
        steps.append({"step": "installPlugin", "pluginData": {"resource": "bundled", "path": "woocommerce.zip"},
                      "options": {"activate": True}})
        steps.append({"step": "runPHP", "code": """<?php
require '/wordpress/wp-load.php';
if (!class_exists('WooCommerce')) throw new RuntimeException('WooCommerce activation failed.');
WC_Install::create_pages();
if (wc_get_page_id('shop') <= 0) throw new RuntimeException('WooCommerce did not create the shop page.');
"""})
    for theme, archive in zip(themes, bundle_themes(themes, scratch), strict=True):
        steps.append({"step": "installTheme", "themeData": {"resource": "bundled", "path": archive},
                      "options": {"activate": False, "targetFolderName": theme.name}})
    # Record that the front-page request actually rendered the selected template.
    steps.append({"step": "writeFile", "path": "/wordpress/wp-content/mu-plugins/i2c-smoke.php",
                  "data": PHP_RENDER_PROBE})
    commerce_steps = list(steps)
    for theme in themes:
        steps.extend([
            {"step": "writeFile", "path": "/tmp/expected-theme", "data": theme.name},
            {"step": "runPHP", "code": PHP_LINT},
            {"step": "activateTheme", "themeFolderName": theme.name},
            {"step": "runPHPWithOptions", "options": {
                "scriptPath": "/wordpress/index.php", "relativeUri": "/", "method": "GET",
                "headers": {"Host": "theme.test"}, "$_SERVER": {"HTTP_HOST": "theme.test", "SERVER_NAME": "theme.test"},
            }},
            {"step": "runPHP", "code": PHP_CONFIRM},
        ])
        if woocommerce_zip:
            commerce_steps.extend([
                {"step": "activateTheme", "themeFolderName": theme.name},
                {"step": "runPHP", "code": PHP_TEST_ORDER},
                {"step": "runPHP", "code": """<?php
if (!file_exists('/tmp/i2c-commerce-complete')) throw new RuntimeException('Order check exited before completion.');
unlink('/tmp/i2c-commerce-complete');
"""},
            ])
    spec = {
        "preferredVersions": {"php": "8.3", "wp": WORDPRESS_RELEASE},
        "features": {"networking": False},
    }
    if woocommerce_zip:
        (scratch / "commerce.json").write_text(json.dumps({**spec, "steps": commerce_steps}), encoding="utf-8")
    blueprint = scratch / "blueprint.json"
    blueprint.write_text(json.dumps({**spec, "steps": steps}), encoding="utf-8")
    return blueprint


PHP_LINT = """<?php
$slug = file_get_contents('/tmp/expected-theme');
$files = new RecursiveIteratorIterator(new RecursiveDirectoryIterator('/wordpress/wp-content/themes/' . $slug));
foreach ($files as $file) {
    if ($file->isFile() && strtolower($file->getExtension()) === 'php') {
        try {
            token_get_all(file_get_contents($file->getPathname()), TOKEN_PARSE);
        } catch (ParseError $error) {
            throw new RuntimeException($file->getPathname() . ':' . $error->getLine() . ': ' . $error->getMessage());
        }
    }
}
"""

PHP_RENDER_PROBE = """<?php
register_shutdown_function(function () {
    $error = error_get_last();
    if ($error && in_array($error['type'], [E_ERROR, E_PARSE, E_COMPILE_ERROR, E_CORE_ERROR, E_USER_ERROR], true)) {
        $message = explode("\\n", $error['message'], 2)[0];
        echo "\\nI2C_PHP_FATAL ", json_encode([$message, $error['file'], $error['line']]), "\\n";
    }
});
add_filter('template_include', function ($template) {
    if (is_front_page() && get_stylesheet() === file_get_contents('/tmp/expected-theme')) {
        ob_start(function ($html) {
            if (http_response_code() === 200 && trim($html) !== '') {
                file_put_contents('/tmp/theme-rendered', 'ok');
            }
            return $html;
        });
    }
    return $template;
}, PHP_INT_MAX);
"""

PHP_CONFIRM = """<?php
if (!file_exists('/tmp/theme-rendered')) {
    throw new RuntimeException('The home page exited before rendering could be verified.');
}
unlink('/tmp/theme-rendered');
"""


PHP_TEST_ORDER = """<?php
require '/wordpress/wp-load.php';
// This disposable store has no payment provider and never sends fixture email.
add_filter('pre_wp_mail', '__return_true');
if (!WC()->cart) wc_load_cart();
WC()->cart->empty_cart();
$parent = new WC_Product_Variable();
$parent->set_name('Cart verification item');
$parent->set_status('publish');
$scent = new WC_Product_Attribute();
$scent->set_name('Scent');
$scent->set_options(['Cedar']);
$scent->set_variation(true);
$parent->set_attributes([$scent]);
$parent->save();
$product = new WC_Product_Variation();
$product->set_parent_id($parent->get_id());
$product->set_attributes(['scent' => 'Cedar']);
$product->set_status('publish');
$product->set_virtual(true);
$product->set_regular_price('10');
$product->set_tax_status('none');
$product->set_manage_stock(true);
$product->set_stock_quantity(5);
$id = $product->save();
WC_Product_Variable::sync($parent->get_id());

function verify_cart_request($route, $body) {
    $request = new WP_REST_Request('POST', '/wc/store/v1/cart/' . $route);
    $request->set_header('Nonce', wp_create_nonce('wc_store_api'));
    $request->set_body_params($body);
    $response = rest_do_request($request);
    $data = json_decode(wp_json_encode($response->get_data()), true, 512, JSON_THROW_ON_ERROR);
    if ($response->get_status() >= 400) {
        throw new RuntimeException($route . ' failed: ' . ($data['message'] ?? $response->get_status()));
    }
    return $data;
}

$cart = verify_cart_request('add-item', [
    'id' => $parent->get_id(), 'quantity' => 1,
    'variation' => [['attribute' => 'Scent', 'value' => 'Cedar']],
]);
$item = $cart['items'][0] ?? [];
if (($item['id'] ?? 0) !== $id || $item['quantity'] !== 1 || (float) WC()->cart->get_cart_contents_total() !== 10.0) {
    throw new RuntimeException('Expected one test item with line total 10.');
}
$cart = verify_cart_request('update-item', ['key' => $item['key'], 'quantity' => 2]);
$line = $cart['items'][0];
$precision = $cart['totals']['currency_minor_unit'];
$expected = 20 * (10 ** $precision);
if ($line['quantity'] !== 2 || (int) $line['totals']['line_total'] !== $expected ||
    (int) $cart['totals']['total_price'] !== $expected) {
    throw new RuntimeException('Changing quantity to two must produce line and cart totals of 20 for the fixture.');
}

$order_id = WC()->checkout()->create_order(['billing_email' => 'buyer@example.invalid', 'payment_method' => '']);
if (is_wp_error($order_id)) throw new RuntimeException($order_id->get_error_message());
$order = wc_get_order($order_id);
if (!$order) throw new RuntimeException('Checkout did not persist an order.');
$lines = array_values($order->get_items());
if (count($lines) !== 1 || $lines[0]->get_variation_id() !== $id ||
    $order->get_customer_id() != 0 || $order->get_item_count() !== 2 ||
    (float) $order->get_total() !== 20.0 || wc_get_product($id)->get_stock_quantity() !== 5) {
    throw new RuntimeException('Expected a persisted guest order for two units and stock of five before processing.');
}
$order->update_status('processing');
if (wc_get_product($id)->get_stock_quantity() !== 3) {
    throw new RuntimeException('Stock must fall from five to three when the order enters processing.');
}
$order->update_status('completed');
if (wc_get_product($id)->get_stock_quantity() !== 3) {
    throw new RuntimeException('Completing the same order must leave stock at three.');
}
file_put_contents('/tmp/i2c-commerce-complete', 'ok');
"""
