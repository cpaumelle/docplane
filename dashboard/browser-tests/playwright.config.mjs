import { defineConfig } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const python = process.env.BT_PYTHON || "python";
const FRONT = Number(process.env.BT_FRONT_PORT || 8600);
const API = Number(process.env.BT_API_PORT || 8610);
const DASH = Number(process.env.BT_DASH_PORT || 8620);
const env = { ...process.env, BT_API_PORT: String(API), BT_DASH_PORT: String(DASH), BT_FRONT_PORT: String(FRONT),
              PYTHONPATH: [path.join(root, "docs-api"), path.join(root, "dashboard"), root].join(path.delimiter) };

export default defineConfig({
  testDir: ".",
  testMatch: /.*\.spec\.mjs/,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  workers: 1,
  fullyParallel: false,
  reporter: [["list"]],
  use: { baseURL: `http://127.0.0.1:${FRONT}`, headless: true, trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: { browserName: "chromium" } }],
  webServer: [
    { command: `${python} ${path.join(here, "serve_docs_api.py")}`, url: `http://127.0.0.1:${API}/healthz`, env, cwd: root, reuseExistingServer: false, timeout: 60_000 },
    { command: `${python} -m uvicorn dashboard.combined_app:app --host 127.0.0.1 --port ${DASH} --log-level warning`, url: `http://127.0.0.1:${DASH}/healthz`,
      env: { ...env, DOCPLANE_API_URL: `http://127.0.0.1:${API}` }, cwd: root, reuseExistingServer: false, timeout: 60_000 },
    { command: `node ${path.join(here, "front.mjs")}`, url: `http://127.0.0.1:${FRONT}/healthz`, env, cwd: root, reuseExistingServer: false, timeout: 30_000 },
  ],
});
