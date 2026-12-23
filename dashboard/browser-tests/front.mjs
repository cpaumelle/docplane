// Minimal stand-in for the production routed front (nginx): same-origin routing only, no behaviour of its own.
//   /api/v1/*, /.well-known/*  -> docs-api      /api/control-plane/*, /assets/*, /  -> dashboard
//   /bt/<name>/                -> a synthetic docs page that carries the REAL reader-surface script from
//                                 mkdocs/overrides/main.html and the REAL inline editor bundle.
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const port = Number(process.env.BT_FRONT_PORT || 8600);
const apiPort = Number(process.env.BT_API_PORT || 8610);
const dashPort = Number(process.env.BT_DASH_PORT || 8620);

// The reader-surface script (page action cluster + Edit) is taken from the shipped template, not copied, so the
// browser tests follow any change to it.
const template = fs.readFileSync(path.join(root, "mkdocs/overrides/main.html"), "utf8");
const scripts = [...template.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
const reader = scripts.find((s) => s.includes("DocPlaneInlineEditor.start"));
if (!reader) throw new Error("reader-surface script not found in mkdocs/overrides/main.html");

function docsPage(urlPath) {
  const name = urlPath.replace(/^\/bt\//, "").replace(/\/$/, "");
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>${name}</title>
<link rel="stylesheet" href="/assets/inline-editor.css"><script src="/assets/inline-editor.js" defer></script></head>
<body><header class="md-header"></header><main><article class="md-content__inner"><h1>Rendered ${name}</h1><p>Rendered body text.</p></article></main>
<script>${reader}</script></body></html>`;
}

function proxy(req, res, target) {
  const upstream = http.request({ host: "127.0.0.1", port: target, path: req.url, method: req.method, headers: { ...req.headers, host: `127.0.0.1:${target}` } },
    (r) => { res.writeHead(r.statusCode, r.headers); r.pipe(res); });
  upstream.on("error", (e) => { res.writeHead(502); res.end(String(e)); });
  req.pipe(upstream);
}

http.createServer((req, res) => {
  const p = new URL(req.url, "http://x").pathname;
  if (p.startsWith("/bt/")) { res.writeHead(200, { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" }); res.end(docsPage(p)); return; }
  if (p.startsWith("/api/v1/") || p.startsWith("/.well-known/")) return proxy(req, res, apiPort);
  return proxy(req, res, dashPort);
}).listen(port, "127.0.0.1", () => console.log(`front on ${port}`));
