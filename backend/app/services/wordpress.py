"""Verify generated themes in a disposable WordPress Playground installation."""

import json
import os
import re
import zipfile
from pathlib import Path

from app.services.coding_workspace import EXCLUDED_DIRS, EXCLUDED_NAMES

PLAYGROUND_PACKAGE = "@wp-playground/cli@3.1.65"
WORDPRESS_RELEASE = "https://wordpress.org/wordpress-7.1.5.zip"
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


def prepare_blueprint(themes: list[Path], scratch: Path) -> Path:
    """Bundle regular theme files. Playground receives no host directory mounts."""
    steps = []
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
            throw new RuntimeException($file->getPathname() . ': ' . $error->getMessage());
        }
    }
}
"""

PHP_RENDER_PROBE = """<?php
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
