from __future__ import annotations

from pathlib import Path

from app.services.coding_workspace import CodingWorkspace

REQUIRED_PAGES = ("Home.tsx", "Shop.tsx", "Wishlist.tsx", "Cart.tsx", "SignIn.tsx")


def missing_scaffold_pages(root: Path) -> list[str]:
    pages = root / "frontend" / "src" / "pages"
    return [name for name in REQUIRED_PAGES if not (pages / name).is_file()]

FILES = {
    "frontend/package.json": '''{
  "name": "generated-storefront",
  "private": true,
  "version": "0.1.0",
  "type": "module",
  "scripts": {
    "test": "vitest run",
    "typecheck": "tsc --noEmit",
    "build": "vite build"
  },
  "dependencies": {
    "react": "18.3.1",
    "react-dom": "18.3.1"
  },
  "devDependencies": {
    "@testing-library/jest-dom": "6.6.3",
    "@testing-library/react": "16.1.0",
    "@testing-library/user-event": "14.5.2",
    "@types/react": "18.3.12",
    "@types/react-dom": "18.3.1",
    "@vitejs/plugin-react": "4.3.4",
    "jsdom": "25.0.1",
    "typescript": "5.6.3",
    "vite": "5.4.21",
    "vitest": "2.1.9"
  }
}''',
    "frontend/index.html": '''<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <meta name="theme-color" content="#f8f7f3" />
    <title>Storefront</title>
  </head>
  <body>
    <div id="root"></div>
    <script type="module" src="/src/main.tsx"></script>
  </body>
</html>''',
    "frontend/vite.config.ts": '''import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: "./src/testSetup.ts",
    include: ["src/**/*.test.{ts,tsx}"],
  },
});''',
    "frontend/tsconfig.json": '''{
  "compilerOptions": {
    "target": "ES2020",
    "useDefineForClassFields": true,
    "lib": ["ES2020", "DOM", "DOM.Iterable"],
    "module": "ESNext",
    "skipLibCheck": true,
    "moduleResolution": "Bundler",
    "allowImportingTsExtensions": true,
    "resolveJsonModule": true,
    "isolatedModules": true,
    "noEmit": true,
    "jsx": "react-jsx",
    "strict": false,
    "types": ["vite/client", "vitest/globals"]
  },
  "include": ["src", "vite.config.ts"]
}''',
    "frontend/src/main.tsx": '''import React from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./index.css";

const root = document.getElementById("root");
if (!root) throw new Error("Root element #root was not found.");

createRoot(root).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);''',
    "frontend/src/App.tsx": '''import { useEffect, useState } from "react";
import { Cart } from "./pages/Cart";
import { Home } from "./pages/Home";
import { Shop } from "./pages/Shop";
import { SignIn } from "./pages/SignIn";
import { Wishlist } from "./pages/Wishlist";

const pages = {
  home: { label: "Home", component: Home },
  shop: { label: "Shop", component: Shop },
  wishlist: { label: "Wishlist", component: Wishlist },
  cart: { label: "Cart", component: Cart },
  sign_in: { label: "Sign in", component: SignIn },
} as const;

type PageKey = keyof typeof pages;

function pageFromHash(): PageKey {
  const key = window.location.hash.slice(1) as PageKey;
  return key in pages ? key : "home";
}

export function App() {
  const [activePage, setActivePage] = useState<PageKey>(pageFromHash);
  const Page = pages[activePage].component;

  useEffect(() => {
    const syncPage = () => setActivePage(pageFromHash());
    window.addEventListener("hashchange", syncPage);
    return () => window.removeEventListener("hashchange", syncPage);
  }, []);

  return (
    <div className="storefront-shell">
      <header className="storefront-header">
        <a className="storefront-brand" href="#home">The Little Store</a>
        <nav aria-label="Main navigation">
          {Object.entries(pages).map(([key, page]) => (
            <a key={key} href={`#${key}`} aria-current={activePage === key ? "page" : undefined}>
              {page.label}
            </a>
          ))}
        </nav>
      </header>
      <main><Page /></main>
    </div>
  );
}''',
    "frontend/src/index.css": '''* { box-sizing: border-box; }
html { min-width: 320px; background: #f8f7f3; }
body { margin: 0; color: #282923; font-family: Inter, ui-sans-serif, system-ui, sans-serif; }
button, input, textarea { font: inherit; }
.storefront-header { display: flex; align-items: center; justify-content: space-between; gap: 1.5rem; padding: 1rem clamp(1rem, 5vw, 4rem); background: #fff; border-bottom: 1px solid #e9e6df; }
.storefront-brand { color: inherit; font-weight: 700; text-decoration: none; }
.storefront-header nav { display: flex; flex-wrap: wrap; gap: 1rem; }
.storefront-header nav a { color: inherit; text-decoration: none; }
.storefront-header nav a[aria-current="page"] { color: #55795a; font-weight: 700; }
@media (max-width: 640px) { .storefront-header { align-items: flex-start; flex-direction: column; } .storefront-header nav { gap: .75rem; } }''',
    "frontend/src/testSetup.ts": '''import "@testing-library/jest-dom/vitest";''',
}


def bootstrap_frontend(workspace: CodingWorkspace) -> list[dict[str, str]]:
    """Create a minimal React/Vite testable shell without replacing generated pages."""
    missing_pages = missing_scaffold_pages(workspace.path)
    if missing_pages:
        raise ValueError("Cannot scaffold the storefront; missing page files: " + ", ".join(missing_pages))
    missing_files = [
        {"path": path, "content": content, "purpose": "Deterministic React/Vite project and test scaffold"}
        for path, content in FILES.items()
        if not (workspace.path / path).exists()
    ]
    if not missing_files:
        return []
    return workspace.write_files(missing_files, allowed_existing_paths=set())
