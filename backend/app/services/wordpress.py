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
WOOCOMMERCE_VERSION = "11.3.1"
WOOCOMMERCE_SHA256 = "1502600c738840f7f9ebfa2f11e1aaff087221a5fc5a2006c51be2d874ae2a09"
CHECK_NAME = "WordPress theme smoke test"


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
    if package.is_file():
        with package.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == WOOCOMMERCE_SHA256:
                return package
    with tempfile.TemporaryDirectory(dir=tools) as staging:
        download = Path(staging) / package.name
        url = f"https://downloads.wordpress.org/plugin/{package.name}"
        digest = hashlib.sha256()
        try:
            with urlopen(url, timeout=45) as response, download.open("wb") as stream:
                while chunk := response.read(128 * 1024):
                    stream.write(chunk)
                    if stream.tell() > 32 * 1024 * 1024:
                        raise ValueError("WooCommerce package exceeds the download limit.")
                    digest.update(chunk)
        except (URLError, TimeoutError) as exc:
            raise OSError(f"Could not download WooCommerce {WOOCOMMERCE_VERSION}: {exc}") from exc
        if digest.hexdigest() != WOOCOMMERCE_SHA256:
            raise ValueError("Downloaded WooCommerce package did not match the pinned SHA-256.")
        download.replace(package)
    return package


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
    size = 0
    count = 0
    for index, theme in enumerate(themes):
        archive = f"theme-{index}.zip"
        with zipfile.ZipFile(scratch / archive, "w", zipfile.ZIP_DEFLATED) as bundle:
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
        steps.append({"step": "installTheme", "themeData": {"resource": "bundled", "path": archive},
                      "options": {"activate": False, "targetFolderName": theme.name}})
    # Record that the front-page request actually rendered the selected template.
    steps.append({"step": "writeFile", "path": "/wordpress/wp-content/mu-plugins/i2c-smoke.php",
                  "data": PHP_RENDER_PROBE})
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
    blueprint = scratch / "blueprint.json"
    blueprint.write_text(json.dumps({
        "preferredVersions": {"php": "8.3", "wp": WORDPRESS_RELEASE},
        "features": {"networking": False}, "steps": steps,
    }), encoding="utf-8")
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
