"""SCOPED_CONTRIBUTOR acceptance on a real migrated PostgreSQL.

Proves, for one principal issued through the bootstrap API with a WORK write
scope, one page prefix and the FINANCIAL_IDENTIFIERS guard:
reads work; an allowed WORK write works and is attributed to it; writes outside
scope get 403; a write carrying a synthetic amount is refused by the guard
without echoing it and leaves no trace.
"""
from __future__ import annotations

import hashlib
import os
from uuid import uuid4

import pytest

if not os.environ.get("DB_HOST"):
    pytest.skip("requires the migrated disposable PostgreSQL", allow_module_level=True)

os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "scoped-contributor-bootstrap")

from fastapi.testclient import TestClient

from app.application import app
from app.db import get_conn

client = TestClient(app)
BOOTSTRAP = {"X-DocPlane-Bootstrap-Token": os.environ["DOCPLANE_BOOTSTRAP_TOKEN"]}
SYNTHETIC_AMOUNT = "Paid £1,234.56 on Tuesday"


def _key() -> str:
    return str(uuid4())


@pytest.fixture(scope="module")
def env():
    token = "dp_scoped_owner_" + uuid4().hex
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind) VALUES ('scoped-e2e-owner', 'AGENT') RETURNING principal_id::text")
        owner_id = cur.fetchone()[0]
        cur.execute("INSERT INTO docplane.api_tokens (principal_id, token_hash, token_prefix) VALUES (%s, %s, %s)",
                    (owner_id, hashlib.sha256(token.encode()).hexdigest(), token[:12]))
        cur.execute("SELECT workspace_id::text FROM docplane.workspaces WHERE workspace_key = 'work'")
        workspace = cur.fetchone()[0]
        conn.commit()
    owner = {"Authorization": "Bearer " + token}
    created = client.post("/api/v1/initiatives", headers={**owner, "Idempotency-Key": _key()}, json={
        "initiative_key": "scoped-e2e-" + uuid4().hex[:12], "workspace_id": workspace,
        "title": "Synthetic scoped-writer initiative", "objective": "Synthetic", "scope": "Synthetic records only"})
    assert created.status_code == 201, created.text

    issued = client.post("/api/v1/bootstrap/principals", headers=BOOTSTRAP, json={
        "display_name": "scoped-writer@e2e", "principal_kind": "AGENT",
        "write_scope": {"work_write": True, "page_path_prefixes": ["team-notes/"],
                        "content_guard": "FINANCIAL_IDENTIFIERS"}})
    assert issued.status_code == 201, issued.text
    scoped = {"Authorization": "Bearer " + issued.json()["token"]}
    return {
        "owner": owner, "scoped": scoped, "workspace": workspace,
        "scoped_id": issued.json()["principal_id"],
        "root": "/api/v1/initiatives/" + created.json()["initiative_id"],
    }


def _brief(env):
    response = client.get(env["root"] + "/brief", headers=env["scoped"])
    assert response.status_code == 200, response.text
    return response.json()


def _update(env, reason: str):
    return client.post(env["root"] + "/updates", headers={**env["scoped"], "Idempotency-Key": _key()}, json={
        "expected_context": _brief(env)["context_token"], "summary": "Synthetic update",
        "reported_producer": "scoped-writer@e2e",
        "changes": [{"item": {"item_id": "SYN-1", "title": "Synthetic item", "state": "OPEN", "stance": "ACTIVE",
                              "reason": reason, "next_action": "Review",
                              "references": [{"reference_type": "PR", "reference_id": "example/project#1"}]}}]})


def test_identity_and_reads(env):
    me = client.get("/api/v1/me", headers=env["scoped"])
    assert me.status_code == 200, me.text
    assert me.json()["authorization_mode"] == "SCOPED_CONTRIBUTOR"
    assert me.json()["write_scope"] == {"work_write": True, "page_path_prefixes": ["team-notes/"],
                                        "content_guard": "FINANCIAL_IDENTIFIERS"}
    assert client.get("/api/v1/pages", headers=env["scoped"]).status_code == 200
    assert _brief(env)["initiative"]["initiative_id"]


def test_allowed_work_write_is_attributed(env):
    response = _update(env, "8242 files counted, revision 5cb9d066")
    assert response.status_code == 201, response.text
    brief = _brief(env)
    assert brief["checkpoint"]["author_principal_id"] == env["scoped_id"]
    capture = client.post("/api/v1/work/captures", headers={**env["scoped"], "Idempotency-Key": _key()},
                          json={"body": "Synthetic finding: 3 rows skipped", "kind": "FINDING"})
    assert capture.status_code == 201, capture.text


def test_writes_outside_scope_are_403(env):
    initiative = client.post("/api/v1/initiatives", headers={**env["scoped"], "Idempotency-Key": _key()}, json={
        "initiative_key": "scoped-e2e-denied-" + uuid4().hex[:8], "workspace_id": env["workspace"],
        "title": "Denied", "objective": "Denied", "scope": "Denied"})
    assert initiative.status_code == 403
    assert initiative.json()["detail"]["code"] == "PRINCIPAL_WRITE_SCOPE_DENIED"

    change = client.post("/api/v1/changes", headers={**env["scoped"], "Idempotency-Key": _key()},
                         json={"workspace_key": "reference", "title": "Synthetic", "purpose": "scope test"})
    assert change.status_code == 201, change.text
    change_id = change.json()["change_id"]
    outside = client.post(f"/api/v1/changes/{change_id}/operations", headers={**env["scoped"], "Idempotency-Key": _key()},
                          json={"operation_type": "CREATE_PAGE", "payload": {
                              "path": "reference/scoped-e2e-" + uuid4().hex[:8] + ".md", "title": "Outside",
                              "nav_path": "Reference/Outside", "content": "# Outside\n"}})
    assert outside.status_code == 403
    assert outside.json()["detail"]["code"] == "PRINCIPAL_PAGE_PATH_SCOPE_DENIED"
    inside = client.post(f"/api/v1/changes/{change_id}/operations", headers={**env["scoped"], "Idempotency-Key": _key()},
                         json={"operation_type": "CREATE_PAGE", "payload": {
                             "path": "team-notes/scoped-e2e-" + uuid4().hex[:8] + ".md", "title": "Inside",
                             "nav_path": "Team Notes/Inside", "content": "# Inside\n"}})
    assert inside.status_code == 201, inside.text

    # A change authored by someone else cannot be extended, validated or published.
    other = client.post("/api/v1/changes", headers={**env["owner"], "Idempotency-Key": _key()},
                        json={"workspace_key": "reference", "title": "Owner's", "purpose": "scope test"})
    other_id = other.json()["change_id"]
    for path in (f"/api/v1/changes/{other_id}/validate",):
        assert client.post(path, headers=env["scoped"]).status_code == 403
    assert client.post(f"/api/v1/changes/{other_id}/publish",
                       headers={**env["scoped"], "Idempotency-Key": _key()}).status_code == 403


def test_guard_refuses_synthetic_amount_without_echo_or_trace(env):
    before = _brief(env)
    refused = _update(env, SYNTHETIC_AMOUNT)
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert detail["code"] == "CONTENT_GUARD_REFUSED"
    assert detail["rule"] == "currency_amount"
    assert detail["field"] == "/changes/0/item/reason"
    assert "1,234" not in refused.text and "£" not in refused.text
    after = _brief(env)
    assert after["initiative"]["version"] == before["initiative"]["version"]
    assert after["context_token"] == before["context_token"]

    capture = client.post("/api/v1/work/captures", headers={**env["scoped"], "Idempotency-Key": _key()},
                          json={"body": "Pay GB82 WEST 1234 5698 7654 32", "kind": "FINDING"})
    assert capture.status_code == 422
    assert capture.json()["detail"]["rule"] == "iban"

    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docplane.events WHERE metadata::text LIKE %s", ("%1,234.56%",))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM work.captures WHERE body LIKE %s", ("%WEST 1234%",))
        assert cur.fetchone()[0] == 0


def test_unguarded_contributor_is_unaffected(env):
    capture = client.post("/api/v1/work/captures", headers={**env["owner"], "Idempotency-Key": _key()},
                          json={"body": "Owner note with a synthetic £5", "kind": "IDEA"})
    assert capture.status_code == 201, capture.text
