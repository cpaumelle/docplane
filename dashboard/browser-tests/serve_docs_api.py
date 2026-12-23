"""Disposable docs-api for the browser tests (#52). Test-only: never imported by the application or any image.

Runs the REAL docs-api application against a disposable, migrated PostgreSQL. Two things differ from production, both
deliberate and both outside what the browser tests assert:
  * the rendered-site build/deploy step is stubbed (the tests prove authoring and publication, not mkdocs);
  * a test-only router under /__test seeds synthetic pages and mints a synthetic contributor token, and reports the
    database row so a test can prove what is actually stored.
All content is synthetic. Credentials are generated at runtime and returned only to the test process.
"""
from __future__ import annotations

import hashlib
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "docs-api"), str(ROOT)]
os.environ.setdefault("DOCPLANE_EVENT_CURSOR_SECRET", "browser-test-cursor-secret-0123456789abcdef")
os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "browser-test-bootstrap")

import uvicorn  # noqa: E402
from fastapi import APIRouter, HTTPException  # noqa: E402

import app.agent_api as agent_api  # noqa: E402
import app.publication as publication  # noqa: E402
from app.application import app  # noqa: E402
from app.db import get_conn  # noqa: E402

_STUB = lambda **kwargs: {"status": "STUBBED"}  # noqa: E731
publication.deploy_current_state = _STUB
agent_api.deploy_current_state = _STUB

router = APIRouter(prefix="/__test")


@router.post("/token")
def token(body: dict) -> dict:
    value = "dp_browser_" + uuid.uuid4().hex
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind) VALUES (%s, 'AGENT') RETURNING principal_id::text",
                    (str(body.get("name") or "browser-test") + "-" + uuid.uuid4().hex[:6],))
        principal_id = cur.fetchone()[0]
        cur.execute("INSERT INTO docplane.api_tokens (principal_id, token_hash, token_prefix) VALUES (%s, %s, %s)",
                    (principal_id, hashlib.sha256(value.encode()).hexdigest(), value[:12]))
        conn.commit()
    return {"token": value}


@router.post("/page")
def seed(body: dict) -> dict:
    path, content = str(body["path"]), str(body["content"])
    title = str(body.get("title") or path)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT workspace_id FROM docplane.workspaces WHERE workspace_key = 'reference'")
        workspace_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO docs.pages (path, title, nav_path, content, revision, workspace_id, status, publication_state, "
            "knowledge_class, verification_state, updated_by) VALUES (%s, %s, %s, %s, %s, %s, 'active', 'PUBLISHED', "
            "'REFERENCE', 'UNVERIFIED', 'browser-test') RETURNING resource_id::text, revision, version",
            (path, title, "Reference/BrowserTests/" + title, content, str(uuid.uuid4()), workspace_id))
        resource_id, revision, version = cur.fetchone()
        conn.commit()
    return {"resource_id": resource_id, "revision": revision, "version": version, "path": path}


@router.get("/page/{resource_id}")
def row(resource_id: str) -> dict:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT content, revision, version, status FROM docs.pages WHERE resource_id = %s", (resource_id,))
        found = cur.fetchone()
        cur.execute("SELECT count(*) FROM docs.page_versions WHERE resource_id = %s", (resource_id,))
        snapshots = cur.fetchone()[0]
    if found is None:
        raise HTTPException(status_code=404)
    return {"content": found[0], "revision": found[1], "version": found[2], "status": found[3], "snapshots": snapshots}


app.include_router(router)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("BT_API_PORT", "8610")), log_level="warning")
