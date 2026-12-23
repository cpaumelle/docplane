"""#112: archival safety through the real change -> validate -> publish path (disposable PostgreSQL, synthetic pages).

The deployment step is stubbed; generated-site behaviour is covered separately. Needs a migrated PostgreSQL.
"""
from __future__ import annotations

import hashlib
import os
import uuid

import pytest

if not os.environ.get("DB_HOST"):
    pytest.skip("requires the migrated disposable PostgreSQL", allow_module_level=True)

os.environ.setdefault("DOCPLANE_EVENT_CURSOR_SECRET", "archive-cursor-secret-0123456789abcdef")
os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "archive-bootstrap")

from fastapi.testclient import TestClient

import app.publication as publication
from app.application import app
from app.db import get_conn

client = TestClient(app)
RUN = uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def stub_deploy(monkeypatch):
    monkeypatch.setattr(publication, "deploy_current_state", lambda **kwargs: {"status": "STUBBED"})


def _mint() -> dict[str, str]:
    token = "dp_archive_" + uuid.uuid4().hex
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind) VALUES (%s, 'AGENT') RETURNING principal_id::text",
                    ("archive-agent-" + RUN,))
        pid = cur.fetchone()[0]
        cur.execute("INSERT INTO docplane.api_tokens (principal_id, token_hash, token_prefix) VALUES (%s, %s, %s)",
                    (pid, hashlib.sha256(token.encode()).hexdigest(), token[:12]))
        conn.commit()
    return {"Authorization": "Bearer " + token}


AUTH = _mint()


def _key() -> str:
    return "archive-" + uuid.uuid4().hex


def _seed(name: str, content: str | None = None, *, area: str = "arch", status: str = "active") -> dict:
    path = f"reference/{area}-{RUN}/{name}.md"
    body = content if content is not None else f"# {name}\n\nbody\n"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT workspace_id FROM docplane.workspaces WHERE workspace_key = 'reference'")
        wid = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO docs.pages (path, title, nav_path, content, revision, workspace_id, status, publication_state, "
            "knowledge_class, verification_state, updated_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'REFERENCE', 'UNVERIFIED', 'archive-test') "
            "RETURNING resource_id::text, revision",
            (path, name, f"Reference/{area}{RUN}/{name}", body, str(uuid.uuid4()), wid, status,
             "PUBLISHED" if status == "active" else "ARCHIVED"))
        rid, rev = cur.fetchone()
        conn.commit()
    return {"resource_id": rid, "revision": rev, "path": path, "content": body}


def _row(resource_id: str) -> dict:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, publication_state, revision, version, content FROM docs.pages WHERE resource_id = %s", (resource_id,))
        return dict(zip(("status", "publication_state", "revision", "version", "content"), cur.fetchone()))


def _redirect(path: str):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT to_path FROM docs.redirects WHERE from_path = %s", (path,))
        r = cur.fetchone()
        return r[0] if r else None


def _change(operations: list[dict]) -> str:
    created = client.post("/api/v1/changes", json={"workspace_key": "reference", "title": "archive " + RUN, "purpose": "archive safety"},
                          headers={**AUTH, "Idempotency-Key": _key()})
    assert created.status_code == 201, created.text
    cid = created.json()["change_id"]
    for op in operations:
        added = client.post(f"/api/v1/changes/{cid}/operations", json=op, headers={**AUTH, "Idempotency-Key": _key()})
        assert added.status_code == 201, added.text
    return cid


def _validate(cid: str) -> dict:
    r = client.post(f"/api/v1/changes/{cid}/validate", headers={**AUTH, "Idempotency-Key": _key()})
    assert r.status_code == 200, r.text
    return r.json()


def _publish(cid: str, key: str | None = None):
    return client.post(f"/api/v1/changes/{cid}/publish", headers={**AUTH, "Idempotency-Key": key or _key()})


def _archive(page): return {"operation_type": "ARCHIVE_PAGE", "page_resource_id": page["resource_id"], "expected_revision": page["revision"], "payload": {}}
def _replace(page, text): return {"operation_type": "REPLACE_DOCUMENT", "page_resource_id": page["resource_id"], "expected_revision": page["revision"], "payload": {"content": text}}
def _restore(page, revision): return {"operation_type": "RESTORE_PAGE", "page_resource_id": page["resource_id"], "expected_revision": revision, "payload": {}}


def _pair(label: str):
    target = _seed(f"{label}-target")
    source = _seed(f"{label}-source", f"# S\n\n[t]({label}-target.md)\n[abs](/{target['path'][:-3]}/)\n")
    return target, source


def test_archiving_a_page_with_active_inbound_links_is_refused_with_actionable_evidence_and_changes_nothing():
    target, source = _pair("refuse")
    cid = _change([_archive(target)])
    _validate(cid)
    published = _publish(cid)
    assert published.status_code == 409, published.text
    detail = published.json()["detail"]
    assert detail["code"] == "CHANGE_VALIDATION_FAILED"
    errors = [e for e in detail["validation"]["errors"] if e["code"] == "ARCHIVE_BREAKS_ACTIVE_REFERENCES"]
    assert len(errors) == 1 and errors[0]["archived_resource_id"] == target["resource_id"] and errors[0]["archived_path"] == target["path"]
    assert {r["source_resource_id"] for r in errors[0]["references"]} == {source["resource_id"]}
    assert {r["source_path"] for r in errors[0]["references"]} == {source["path"]}
    assert all(r["line"] >= 1 and r["link_target"] for r in errors[0]["references"])
    assert "same change" in errors[0]["remedy"]
    assert _row(target["resource_id"])["status"] == "active" and _row(target["resource_id"])["revision"] == target["revision"]


def test_validate_reports_the_same_evidence_as_publish_would():
    target, source = _pair("consistent")
    cid = _change([_archive(target)])
    validation = _validate(cid)
    flat = repr(validation)
    assert "ARCHIVE_BREAKS_ACTIVE_REFERENCES" in flat and source["path"] in flat
    assert _publish(cid).status_code == 409


def test_same_publication_link_repair_then_archive_publishes_with_status_evidence():
    target, source = _pair("repair")
    cid = _change([_replace(source, "# S\n\nno link now\n"), _archive(target)])
    validation = _validate(cid)
    result = _publish(cid)
    assert result.status_code == 200, result.text
    receipt = result.json()["publication_receipt"]
    entry = next(p for p in receipt["pages"] if p["resource_id"] == target["resource_id"])
    assert (entry["status_before"], entry["status_after"]) == ("active", "archived")
    src_entry = next(p for p in receipt["pages"] if p["resource_id"] == source["resource_id"])
    assert (src_entry["status_before"], src_entry["status_after"]) == ("active", "active") and src_entry["content_changed"]
    impact = receipt["archive_impact"]
    assert [a["resource_id"] for a in impact["archived"]] == [target["resource_id"]]
    assert impact["broken_references"] == [] and impact["restored"] == []
    assert _row(target["resource_id"])["status"] == "archived" and _row(target["resource_id"])["publication_state"] == "ARCHIVED"
    assert repr(validation).count(target["path"]) >= 1


def test_jointly_archived_source_and_target_publish():
    target, source = _pair("joint")
    result = _publish(_change([_archive(target), _archive(source)]))
    assert result.status_code == 200, result.text
    assert len(result.json()["publication_receipt"]["archive_impact"]["archived"]) == 2


def test_an_explicit_successor_redirect_in_the_same_change_covers_the_reference():
    target, source = _pair("redirect")
    successor = _seed("redirect-successor")
    cid = _change([_archive(target), {"operation_type": "ADD_REDIRECT", "payload": {"from_path": target["path"], "to_path": successor["path"]}}])
    result = _publish(cid)
    assert result.status_code == 200, result.text
    impact = result.json()["publication_receipt"]["archive_impact"]
    assert impact["broken_references"] == [] and impact["redirect_covered_references"]
    assert {i["redirect_to"] for i in impact["redirect_covered_references"]} == {successor["path"]}
    assert _redirect(target["path"]) == successor["path"]
    assert _row(source["resource_id"])["status"] == "active"


def test_protected_evidence_is_reported_separately_and_does_not_block():
    target = _seed("protected-target")
    keeper = _seed("protected-example", f"# E\n\n```md\n[t](protected-target.md)\n```\n\nInline `[t](protected-target.md)`.\n")
    result = _publish(_change([_archive(target)]))
    assert result.status_code == 200, result.text
    impact = result.json()["publication_receipt"]["archive_impact"]
    assert impact["broken_references"] == []
    assert {(i["source_resource_id"], i["reason"]) for i in impact["protected_references"]} >= {
        (keeper["resource_id"], "fenced_code"), (keeper["resource_id"], "inline_code")}
    assert _row(keeper["resource_id"])["content"] == keeper["content"]      # protected content untouched


def test_historical_debt_does_not_block_an_unrelated_publication():
    dead = _seed("debt-dead", status="archived")
    stale = _seed("debt-stale", "# Stale\n\n[dead](debt-dead.md)\n")
    other = _seed("debt-other")
    result = _publish(_change([_archive(other)]))
    assert result.status_code == 200, result.text
    assert result.json()["publication_receipt"]["archive_impact"]["broken_references"] == []
    edit = _publish(_change([_replace(stale, "# Stale\n\n[dead](debt-dead.md)\n\nmore\n")]))
    assert edit.status_code == 200, edit.text      # editing a page that already carries a dead link is not archival


def test_archive_restore_cycle_and_idempotent_replay():
    target, source = _pair("cycle")
    refused = _publish(_change([_archive(target)]))
    assert refused.status_code == 409
    cid = _change([_replace(source, "# S\n\nclean\n"), _archive(target)])
    key = _key()
    first = _publish(cid, key)
    assert first.status_code == 200, first.text
    again = _publish(cid, key)
    assert again.status_code == 200 and again.json()["publication_receipt"] == first.json()["publication_receipt"]   # replay unchanged
    archived_revision = _row(target["resource_id"])["revision"]
    restored = _publish(_change([_restore(target, archived_revision)]))
    assert restored.status_code == 200, restored.text
    impact = restored.json()["publication_receipt"]["archive_impact"]
    assert [r["resource_id"] for r in impact["restored"]] == [target["resource_id"]] and impact["archived"] == []
    entry = next(p for p in restored.json()["publication_receipt"]["pages"] if p["resource_id"] == target["resource_id"])
    assert (entry["status_before"], entry["status_after"]) == ("archived", "active")
    assert _row(target["resource_id"])["status"] == "active"


def test_restore_over_an_existing_redirect_is_still_refused():
    target = _seed("guard-target")
    successor = _seed("guard-successor")
    assert _publish(_change([_archive(target), {"operation_type": "ADD_REDIRECT",
                                                "payload": {"from_path": target["path"], "to_path": successor["path"]}}])).status_code == 200
    rev = _row(target["resource_id"])["revision"]
    cid = _change([_restore(target, rev)])
    refused = _publish(cid)
    assert refused.status_code in (409, 422), refused.text
    assert _row(target["resource_id"])["status"] == "archived"


def test_stale_revision_archive_is_still_refused():
    target = _seed("stale-target")
    cid = _change([{**_archive(target), "expected_revision": str(uuid.uuid4())}])
    refused = _publish(cid)
    assert refused.status_code == 409 and "PAGE_REVISION_STALE" in refused.text
    assert _row(target["resource_id"])["status"] == "active"


def test_archived_page_leaves_default_listing_and_search_but_identity_and_history_stay_readable():
    page = _seed("api-visible", "# V\n\nneedle-" + RUN + "\n")
    before = _row(page["resource_id"])
    assert any(p["resource_id"] == page["resource_id"] for p in client.get("/api/v1/pages?limit=2000", headers=AUTH).json()["pages"])
    assert _publish(_change([_archive(page)])).status_code == 200
    after = _row(page["resource_id"])
    assert after["revision"] != before["revision"] and after["version"] == before["version"] + 1       # revision identity rotates
    listing = client.get("/api/v1/pages?limit=2000", headers=AUTH).json()["pages"]
    assert all(p["resource_id"] != page["resource_id"] for p in listing)                                # not in default listing
    assert page["resource_id"] in {p["resource_id"] for p in client.get("/api/v1/pages?status=archived&limit=2000", headers=AUTH).json()["pages"]}
    hits = client.get(f"/api/v1/search?q=needle-{RUN}", headers=AUTH).json()["results"]
    assert hits == []                                                                                   # not in default search
    assert [h["resource_id"] for h in client.get(f"/api/v1/search?q=needle-{RUN}&include_archived=true", headers=AUTH).json()["results"]] == [page["resource_id"]]
    got = client.get(f"/api/v1/pages/{page['resource_id']}", headers=AUTH)
    assert got.status_code == 200 and got.json()["status"] == "archived" and "needle-" + RUN in got.json()["content"]   # identity and content preserved
    history = client.get(f"/api/v1/pages/{page['resource_id']}/history", headers=AUTH)
    assert history.status_code == 200 and before["revision"] in history.text                            # the pre-archive revision is in history
