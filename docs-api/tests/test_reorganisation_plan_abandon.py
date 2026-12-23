"""Reorganisation-plan abandonment (#55) on a real migrated PostgreSQL.

ABANDONED is terminal. The verb mirrors POST /api/v1/changes/{id}/abandon: required
Idempotency-Key, a reason, an audit event, replay by the same key, 409 for a
published plan. Races with publication are driven deterministically at the two
points where the publish path leaves the plan row unlocked, plus a real
concurrent-abandon check. Everything here is synthetic.
"""
from __future__ import annotations

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

if not os.environ.get("DB_HOST"):
    pytest.skip("requires the migrated disposable PostgreSQL", allow_module_level=True)

os.environ.setdefault("DOCPLANE_EVENT_CURSOR_SECRET", "abandon-cursor-secret-0123456789abcdef")
os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "abandon-bootstrap")

from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.reorganisation_api as reorganisation_api
from app.application import app
from app.db import get_conn

client = TestClient(app)
RUN = uuid4().hex[:8]


def _key() -> str:
    return "abandon-" + uuid4().hex


def _mint() -> dict[str, str]:
    token = "dp_abandon_" + uuid4().hex
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind) VALUES (%s, 'AGENT') RETURNING principal_id::text",
                    ("abandon-agent-" + RUN,))
        principal_id = cur.fetchone()[0]
        cur.execute("INSERT INTO docplane.api_tokens (principal_id, token_hash, token_prefix) VALUES (%s, %s, %s)",
                    (principal_id, hashlib.sha256(token.encode()).hexdigest(), token[:12]))
        conn.commit()
    return {"Authorization": "Bearer " + token}


AUTH = _mint()


def _post(path: str, body: dict | None = None, key: str | None = None, headers=None):
    return client.post("/api/v1/reorganisation/plans" + path, json=body if body is not None else {},
                       headers={**(headers or AUTH), "Idempotency-Key": key or _key()})


def _seed_page(path: str) -> str:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT workspace_id FROM docplane.workspaces WHERE workspace_key = 'reference'")
        workspace_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO docs.pages (path, title, nav_path, content, revision, workspace_id, status, publication_state, knowledge_class, updated_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'active', 'PUBLISHED', 'REFERENCE', 'abandon-test') RETURNING resource_id::text",
            (path, "Abandon " + path, "Reference/Abandon/" + path.rsplit("/", 1)[-1], "# body\n", str(uuid4()), workspace_id))
        resource_id = cur.fetchone()[0]
        conn.commit()
    return resource_id


def _plan_with_redirect() -> dict:
    target = f"reference/abandon-target-{uuid4().hex[:8]}.md"
    _seed_page(target)
    plan = _post("", {"title": "abandon test", "purpose": "synthetic", "workspace_key": "reference"})
    assert plan.status_code == 201, plan.text
    plan = plan.json()
    added = _post(f"/{plan['plan_id']}/operations", {
        "operation_type": "ADD_REDIRECT",
        "payload": {"from_path": f"reference/abandon-old-{uuid4().hex[:8]}.md", "to_path": target}})
    assert added.status_code == 201, added.text
    return plan


def _row(plan_id: str) -> tuple:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, version, linked_change_id::text, (SELECT count(*) FROM docs.reorganisation_operations o WHERE o.plan_id = p.plan_id) "
                    "FROM docs.reorganisation_plans p WHERE plan_id = %s", (plan_id,))
        return cur.fetchone()


def _events(plan_id: str) -> int:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docplane.events WHERE event_type = 'REORGANISATION_PLAN_ABANDONED' AND resource_id = %s", (plan_id,))
        return cur.fetchone()[0]


def _set_status(plan_id: str, status: str) -> None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE docs.reorganisation_plans SET status = %s, published_at = CASE WHEN %s = 'PUBLISHED' THEN now() END WHERE plan_id = %s",
                    (status, status, plan_id))
        conn.commit()


def test_abandon_records_reason_receipt_and_audit_event_and_is_listed():
    plan = _plan_with_redirect()
    response = _post(f"/{plan['plan_id']}/abandon", {"reason": "rehearsal complete"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ABANDONED"
    assert body["permitted_actions"] == ["read"]
    assert body["failure_receipt"]["reason"] == "rehearsal complete"
    assert body["failure_receipt"]["code"] == "PLAN_ABANDONED_BY_CONTRIBUTOR"
    assert _events(plan["plan_id"]) == 1
    listed = client.get("/api/v1/reorganisation/plans?status=ABANDONED", headers=AUTH).json()["plans"]
    assert plan["plan_id"] in {item["plan_id"] for item in listed}
    assert all(item["status"] == "ABANDONED" for item in listed)
    openl = client.get("/api/v1/reorganisation/plans", headers=AUTH).json()["plans"]
    assert plan["plan_id"] not in {item["plan_id"] for item in openl}
    everything = client.get("/api/v1/reorganisation/plans?status=all", headers=AUTH).json()["plans"]
    assert plan["plan_id"] in {item["plan_id"] for item in everything}
    assert client.get("/api/v1/reorganisation/plans?status=NOPE", headers=AUTH).status_code == 422


def test_default_reason_and_required_idempotency_key():
    plan = _plan_with_redirect()
    assert client.post(f"/api/v1/reorganisation/plans/{plan['plan_id']}/abandon", json={}, headers=AUTH).status_code == 422
    assert _row(plan["plan_id"])[0] == "DRAFT"
    ok = _post(f"/{plan['plan_id']}/abandon", {})
    assert ok.status_code == 200 and ok.json()["failure_receipt"]["reason"] == "Abandoned by contributor"


def test_replay_with_the_same_key_is_idempotent_and_a_different_request_conflicts():
    plan = _plan_with_redirect()
    key = _key()
    first = _post(f"/{plan['plan_id']}/abandon", {"reason": "r1"}, key=key)
    again = _post(f"/{plan['plan_id']}/abandon", {"reason": "r1"}, key=key)
    assert first.status_code == again.status_code == 200
    assert first.json()["version"] == again.json()["version"]
    assert _events(plan["plan_id"]) == 1
    for body, other_key in (({"reason": "r2"}, key), ({"reason": "r1"}, _key())):
        conflict = _post(f"/{plan['plan_id']}/abandon", body, key=other_key)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert _events(plan["plan_id"]) == 1


@pytest.mark.parametrize("state", ["DRAFT", "ANALYZED", "VALIDATED", "FAILED"])
def test_every_unpublished_state_can_be_abandoned(state):
    plan = _plan_with_redirect()
    _set_status(plan["plan_id"], state)
    assert _post(f"/{plan['plan_id']}/abandon", {"reason": state}).status_code == 200
    assert _row(plan["plan_id"])[0] == "ABANDONED"


def test_a_published_plan_cannot_be_abandoned_and_is_preserved():
    plan = _plan_with_redirect()
    _set_status(plan["plan_id"], "PUBLISHED")
    before = _row(plan["plan_id"])
    refused = _post(f"/{plan['plan_id']}/abandon", {"reason": "too late"})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "PLAN_ALREADY_PUBLISHED"
    assert _row(plan["plan_id"]) == before and _events(plan["plan_id"]) == 0


def test_unknown_plan_is_404():
    assert _post(f"/{uuid4()}/abandon", {}).status_code == 404


def test_abandoned_is_terminal_on_every_mutation_path():
    plan = _plan_with_redirect()
    assert _post(f"/{plan['plan_id']}/abandon", {"reason": "done"}).status_code == 200
    before = _row(plan["plan_id"])
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docs.changes")
        changes_before = cur.fetchone()[0]
    attempts = {
        "operations": _post(f"/{plan['plan_id']}/operations", {"operation_type": "REMOVE_REDIRECT", "payload": {"from_path": "reference/x-old.md"}}),
        "analyze": _post(f"/{plan['plan_id']}/analyze"),
        "validate": _post(f"/{plan['plan_id']}/validate"),
        "publish": _post(f"/{plan['plan_id']}/publish"),
    }
    assert attempts["operations"].status_code == 409
    for name in ("analyze", "validate", "publish"):
        assert attempts[name].status_code == 409, (name, attempts[name].text)
        assert attempts[name].json()["detail"]["code"] == "PLAN_ABANDONED", name
    assert _row(plan["plan_id"]) == before, "nothing may change an abandoned plan"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docs.changes")
        assert cur.fetchone()[0] == changes_before, "publish must not create a change"


def test_abandon_between_publication_start_and_publication_abandons_the_linked_change(monkeypatch):
    """The publish path commits the plan's linked change, then publishes it in a
    separate transaction, leaving the plan row unlocked in between. An abandon landing
    there must win: the change is abandoned with the plan and publication is refused."""
    plan = _plan_with_redirect()
    assert _post(f"/{plan['plan_id']}/validate").status_code == 200
    real = reorganisation_api.publish_change
    seen = {}

    def abandon_first(change_id, principal):
        seen["change_id"] = change_id
        racing = _post(f"/{plan['plan_id']}/abandon", {"reason": "raced"})
        seen["abandon"] = racing.status_code
        return real(change_id, principal)

    monkeypatch.setattr(reorganisation_api, "publish_change", abandon_first)
    published = _post(f"/{plan['plan_id']}/publish")
    assert seen["abandon"] == 200
    assert published.status_code == 409, published.text
    assert _row(plan["plan_id"])[0] == "ABANDONED"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status FROM docs.changes WHERE change_id = %s", (seen["change_id"],))
        assert cur.fetchone()[0] == "ABANDONED"
        cur.execute("SELECT count(*) FROM docs.redirects r JOIN docs.reorganisation_operations o ON o.payload->>'from_path' = r.from_path WHERE o.plan_id = %s",
                    (plan["plan_id"],))
        assert cur.fetchone()[0] == 0, "an abandoned plan must not have published its redirect"


def test_abandon_after_the_change_published_is_refused_and_the_plan_ends_published(monkeypatch):
    plan = _plan_with_redirect()
    assert _post(f"/{plan['plan_id']}/validate").status_code == 200
    seen = {}

    def published_then_abandon(change_id, principal):
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE docs.changes SET status = 'PUBLISHED', published_at = now() WHERE change_id = %s", (change_id,))
            conn.commit()
        racing = _post(f"/{plan['plan_id']}/abandon", {"reason": "too late"})
        seen["abandon"] = (racing.status_code, racing.json()["detail"]["code"])
        return {"publication_receipt": {"synthetic": True}}

    monkeypatch.setattr(reorganisation_api, "publish_change", published_then_abandon)
    published = _post(f"/{plan['plan_id']}/publish")
    assert seen["abandon"] == (409, "PLAN_ALREADY_PUBLISHED")
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "PUBLISHED"
    assert _events(plan["plan_id"]) == 0


def test_final_publication_step_never_overwrites_an_abandoned_plan(monkeypatch):
    """Defence in depth: even if an abandon slipped past the linked-change handshake,
    the closing UPDATE refuses to turn ABANDONED into PUBLISHED."""
    plan = _plan_with_redirect()
    assert _post(f"/{plan['plan_id']}/validate").status_code == 200

    def force_abandoned(change_id, principal):
        _set_status(plan["plan_id"], "ABANDONED")
        return {"publication_receipt": {}}

    monkeypatch.setattr(reorganisation_api, "publish_change", force_abandoned)
    response = _post(f"/{plan['plan_id']}/publish")
    assert response.status_code == 409 and response.json()["detail"]["code"] == "PLAN_ABANDONED"
    assert _row(plan["plan_id"])[0] == "ABANDONED"


def test_concurrent_abandons_converge_on_one_terminal_state_and_one_event():
    plan = _plan_with_redirect()
    key = _key()
    version_before = _row(plan["plan_id"])[1]

    def call(_):
        return TestClient(app).post(f"/api/v1/reorganisation/plans/{plan['plan_id']}/abandon",
                                    json={"reason": "same"}, headers={**AUTH, "Idempotency-Key": key})

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(call, range(8)))
    assert {r.status_code for r in results} == {200}
    assert _row(plan["plan_id"])[0] == "ABANDONED" and _row(plan["plan_id"])[1] == version_before + 1
    assert _events(plan["plan_id"]) == 1

    other = _plan_with_redirect()

    def call_distinct(i):
        return TestClient(app).post(f"/api/v1/reorganisation/plans/{other['plan_id']}/abandon",
                                    json={"reason": f"r{i}"}, headers={**AUTH, "Idempotency-Key": _key()})

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(call_distinct, range(8)))
    assert sorted(r.status_code for r in results) == [200] + [409] * 7
    assert _events(other["plan_id"]) == 1


def test_openapi_declares_the_verb_with_a_required_idempotency_key():
    parameters = app.openapi()["paths"]["/api/v1/reorganisation/plans/{plan_id}/abandon"]["post"]["parameters"]
    header = next(p for p in parameters if p["name"] == "Idempotency-Key")
    assert header["in"] == "header" and header["required"] is True
