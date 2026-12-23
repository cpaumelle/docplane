"""Per-page before/after evidence in direct-publication receipts (#59).

The receipt of a publication used to carry only counts and a candidate identity, so a
caller could not tell from the receipt whether a change touched a page's content, its
classification metadata, or both. It now lists every touched page with its revision,
version, metadata_version and content hashes before and after, and says whether the
content and the metadata changed. The addition is descriptive: the revision, optimistic
concurrency and verification-outdating semantics asserted below are the ones that
existed before. Synthetic pages only; the deployment step is stubbed. Needs a migrated
PostgreSQL.
"""
from __future__ import annotations

import hashlib
import os
import uuid

import pytest

if not os.environ.get("DB_HOST"):
    pytest.skip("requires the migrated disposable PostgreSQL", allow_module_level=True)

os.environ.setdefault("DOCPLANE_EVENT_CURSOR_SECRET", "receipt-cursor-secret-0123456789abcdef")
os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "receipt-bootstrap")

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
    token = "dp_receipt_" + uuid.uuid4().hex
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind) VALUES (%s, 'AGENT') RETURNING principal_id::text",
                    ("receipt-agent-" + RUN,))
        principal_id = cur.fetchone()[0]
        cur.execute("INSERT INTO docplane.api_tokens (principal_id, token_hash, token_prefix) VALUES (%s, %s, %s)",
                    (principal_id, hashlib.sha256(token.encode()).hexdigest(), token[:12]))
        conn.commit()
    return {"Authorization": "Bearer " + token}


AUTH = _mint()


def _key() -> str:
    return "receipt-" + uuid.uuid4().hex


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _seed(name: str, *, verified: bool = False) -> dict:
    path = f"reference/receipt-{name}-{RUN}.md"
    content = f"# Receipt {name}\n\nbody\n"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT workspace_id FROM docplane.workspaces WHERE workspace_key = 'reference'")
        workspace_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO docs.pages (path, title, nav_path, content, revision, workspace_id, status, publication_state, "
            "knowledge_class, verification_state, updated_by) VALUES (%s, %s, %s, %s, %s, %s, 'active', 'PUBLISHED', "
            "'REFERENCE', %s, 'receipt-test') RETURNING resource_id::text, revision, version, metadata_version",
            (path, "Receipt " + name, f"Reference/Receipt/{name}-{RUN}", content, str(uuid.uuid4()), workspace_id,
             "VERIFIED" if verified else "UNVERIFIED"))
        resource_id, revision, version, metadata_version = cur.fetchone()
        if verified:
            cur.execute("SELECT principal_id FROM docplane.principals LIMIT 1")
            cur.execute("INSERT INTO docs.page_verifications (page_resource_id, page_revision, verification_state, verifier_principal_id) "
                        "SELECT %s, %s, 'VERIFIED', principal_id FROM docplane.principals LIMIT 1", (resource_id, revision))
        conn.commit()
    return {"resource_id": resource_id, "revision": revision, "version": version, "metadata_version": metadata_version,
            "content": content, "path": path}


def _publish(operations: list[dict]) -> dict:
    created = client.post("/api/v1/changes", json={"workspace_key": "reference", "title": "receipt " + RUN, "purpose": "receipt evidence"},
                          headers={**AUTH, "Idempotency-Key": _key()})
    assert created.status_code == 201, created.text
    change_id = created.json()["change_id"]
    for operation in operations:
        added = client.post(f"/api/v1/changes/{change_id}/operations", json=operation, headers={**AUTH, "Idempotency-Key": _key()})
        assert added.status_code == 201, added.text
    published = client.post(f"/api/v1/changes/{change_id}/publish", headers={**AUTH, "Idempotency-Key": _key()})
    assert published.status_code == 200, published.text
    return published.json()


def _row(resource_id: str) -> dict:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT revision, version, metadata_version, verification_state, content, title, knowledge_class "
                    "FROM docs.pages WHERE resource_id = %s", (resource_id,))
        keys = ("revision", "version", "metadata_version", "verification_state", "content", "title", "knowledge_class")
        return dict(zip(keys, cur.fetchone()))


def _entry(receipt: dict, resource_id: str) -> dict:
    matches = [item for item in receipt["pages"] if item["resource_id"] == resource_id]
    assert len(matches) == 1, receipt["pages"]
    return matches[0]


def test_a_content_change_reports_content_changed_with_hashes_and_the_new_revision():
    page = _seed("content")
    new_content = "# Receipt content\n\nchanged body\n"
    result = _publish([{"operation_type": "REPLACE_DOCUMENT", "page_resource_id": page["resource_id"],
                        "expected_revision": page["revision"], "payload": {"content": new_content}}])
    receipt = result["publication_receipt"]
    entry = _entry(receipt, page["resource_id"])
    row = _row(page["resource_id"])
    assert (entry["content_changed"], entry["metadata_changed"], entry["created"]) == (True, False, False)
    assert entry["metadata_fields_changed"] == []
    assert entry["revision_before"] == page["revision"] and entry["revision_after"] == row["revision"] != page["revision"]
    assert (entry["version_before"], entry["version_after"]) == (page["version"], page["version"] + 1) and row["version"] == entry["version_after"]
    assert (entry["metadata_version_before"], entry["metadata_version_after"]) == (page["metadata_version"], page["metadata_version"])
    assert entry["content_sha256_before"] == _sha(page["content"]) and entry["content_sha256_after"] == _sha(new_content) == _sha(row["content"])
    assert (receipt["pages_content_changed"], receipt["pages_metadata_changed"]) == (1, 0)


def test_a_metadata_only_publication_still_rotates_revision_and_says_content_did_not_change():
    """Publication-bound PATCH_METADATA is a content-revision event even though the body is
    untouched. The receipt now states that explicitly instead of leaving it to be inferred."""
    page = _seed("metadata")
    result = _publish([{"operation_type": "PATCH_METADATA", "page_resource_id": page["resource_id"],
                        "expected_revision": page["revision"], "payload": {"title": "Receipt metadata renamed", "criticality": "IMPORTANT"}}])
    receipt = result["publication_receipt"]
    entry = _entry(receipt, page["resource_id"])
    row = _row(page["resource_id"])
    assert (entry["content_changed"], entry["metadata_changed"]) == (False, True)
    assert set(entry["metadata_fields_changed"]) == {"title", "criticality"}
    assert entry["content_sha256_before"] == entry["content_sha256_after"] == _sha(page["content"])
    assert entry["revision_after"] == row["revision"] != page["revision"], "existing semantics: the revision still rotates"
    assert (entry["version_before"], entry["version_after"]) == (page["version"], page["version"] + 1)
    assert (entry["metadata_version_before"], entry["metadata_version_after"]) == (page["metadata_version"], page["metadata_version"] + 1)
    assert row["title"] == "Receipt metadata renamed"
    assert (receipt["pages_content_changed"], receipt["pages_metadata_changed"]) == (0, 1)


def test_verification_is_still_outdated_and_the_receipt_records_it():
    page = _seed("verified", verified=True)
    result = _publish([{"operation_type": "PATCH_METADATA", "page_resource_id": page["resource_id"],
                        "expected_revision": page["revision"], "payload": {"knowledge_class": "POLICY"}}])
    entry = _entry(result["publication_receipt"], page["resource_id"])
    assert (entry["verification_state_before"], entry["verification_state_after"]) == ("VERIFIED", "OUTDATED")
    assert _row(page["resource_id"])["verification_state"] == "OUTDATED"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT verification_state FROM docs.page_verifications WHERE page_resource_id = %s", (page["resource_id"],))
        assert {row[0] for row in cur.fetchall()} == {"OUTDATED"}


def test_a_stale_expected_revision_is_still_refused_and_writes_no_receipt():
    page = _seed("stale")
    first = _publish([{"operation_type": "REPLACE_DOCUMENT", "page_resource_id": page["resource_id"],
                       "expected_revision": page["revision"], "payload": {"content": "# Receipt stale\n\nfirst\n"}}])
    assert first["status"] == "PUBLISHED"
    created = client.post("/api/v1/changes", json={"workspace_key": "reference", "title": "stale", "purpose": "stale"},
                          headers={**AUTH, "Idempotency-Key": _key()}).json()["change_id"]
    stale = client.post(f"/api/v1/changes/{created}/operations", headers={**AUTH, "Idempotency-Key": _key()},
                        json={"operation_type": "REPLACE_DOCUMENT", "page_resource_id": page["resource_id"],
                              "expected_revision": page["revision"], "payload": {"content": "# Receipt stale\n\nsecond\n"}})
    assert stale.status_code in (201, 409, 422)
    published = client.post(f"/api/v1/changes/{created}/publish", headers={**AUTH, "Idempotency-Key": _key()})
    assert published.status_code == 409
    assert "# Receipt stale\n\nfirst" in _row(page["resource_id"])["content"]


def test_created_and_multi_page_publications_list_every_touched_page_sorted():
    existing = _seed("multi-a")
    new_path = f"reference/receipt-created-{RUN}.md"
    result = _publish([
        {"operation_type": "CREATE_PAGE", "payload": {"path": new_path, "title": "Receipt created", "nav_path": f"Reference/Receipt/created-{RUN}",
                                                      "content": "# Receipt created\n\nnew\n", "knowledge_class": "REFERENCE"}},
        {"operation_type": "REPLACE_DOCUMENT", "page_resource_id": existing["resource_id"], "expected_revision": existing["revision"],
         "payload": {"content": "# Receipt multi-a\n\nedited\n"}},
    ])
    receipt = result["publication_receipt"]
    assert len(receipt["pages"]) == 2
    assert [item["path_after"] for item in receipt["pages"]] == sorted(item["path_after"] for item in receipt["pages"])
    created = next(item for item in receipt["pages"] if item["path_after"] == new_path)
    assert created["created"] is True and created["revision_before"] is None and created["version_before"] is None
    assert (created["version_after"], created["metadata_version_after"]) == (1, 1)
    assert created["content_sha256_before"] is None and created["content_sha256_after"] == _sha("# Receipt created\n\nnew\n")
    assert created["revision_after"] == _row(created["resource_id"])["revision"]
    assert (receipt["pages_content_changed"], receipt["pages_metadata_changed"]) == (2, 1)


def test_replay_returns_the_stored_receipt_unchanged():
    page = _seed("replay")
    created = client.post("/api/v1/changes", json={"workspace_key": "reference", "title": "replay", "purpose": "replay"},
                          headers={**AUTH, "Idempotency-Key": _key()}).json()["change_id"]
    assert client.post(f"/api/v1/changes/{created}/operations", headers={**AUTH, "Idempotency-Key": _key()},
                       json={"operation_type": "REPLACE_DOCUMENT", "page_resource_id": page["resource_id"],
                             "expected_revision": page["revision"], "payload": {"content": "# Receipt replay\n\nv2\n"}}).status_code == 201
    first = client.post(f"/api/v1/changes/{created}/publish", headers={**AUTH, "Idempotency-Key": _key()}).json()
    again = client.post(f"/api/v1/changes/{created}/publish", headers={**AUTH, "Idempotency-Key": _key()})
    assert again.status_code == 200
    assert again.json()["publication_receipt"] == first["publication_receipt"]
    assert _row(page["resource_id"])["version"] == page["version"] + 1, "the replay must not publish a second time"


def test_receipts_written_before_the_addition_stay_readable():
    page = _seed("legacy")
    result = _publish([{"operation_type": "REPLACE_DOCUMENT", "page_resource_id": page["resource_id"],
                        "expected_revision": page["revision"], "payload": {"content": "# Receipt legacy\n\nv2\n"}}])
    change_id = result["change_id"]
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE docs.changes SET publication_receipt = publication_receipt - 'pages' - 'pages_content_changed' - 'pages_metadata_changed' "
                    "WHERE change_id = %s", (change_id,))
        conn.commit()
    again = client.post(f"/api/v1/changes/{change_id}/publish", headers={**AUTH, "Idempotency-Key": _key()})
    assert again.status_code == 200
    legacy = again.json()["publication_receipt"]
    assert "pages" not in legacy and legacy["contract_version"] == "direct-publication-v1" and legacy["operations_applied"] == 1
    assert client.get(f"/api/v1/changes/{change_id}", headers=AUTH).status_code == 200


def test_the_independent_classification_route_binds_metadata_version_and_leaves_the_revision_alone():
    """The contrast the architecture page documents: /classification does not rotate the
    content revision, does not bump version and does not outdate verification."""
    page = _seed("classify", verified=True)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT workspace_id::text FROM docs.pages WHERE resource_id = %s", (page["resource_id"],))
        workspace_id = cur.fetchone()[0]
    body = {"workspace_id": workspace_id, "publication_state": "PUBLISHED", "knowledge_class": "POLICY", "criticality": "NORMAL",
            "owner_principal_id": None, "reason": "classify without republishing", "expected_metadata_version": page["metadata_version"]}
    response = client.post(f"/api/v1/pages/{page['resource_id']}/classification", json=body, headers={**AUTH, "Idempotency-Key": _key()})
    assert response.status_code == 200, response.text
    row = _row(page["resource_id"])
    assert row["revision"] == page["revision"] and row["version"] == page["version"]
    assert row["metadata_version"] == page["metadata_version"] + 1 and row["knowledge_class"] == "POLICY"
    assert row["verification_state"] == "VERIFIED"
    stale = client.post(f"/api/v1/pages/{page['resource_id']}/classification", json=body, headers={**AUTH, "Idempotency-Key": _key()})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "PAGE_METADATA_VERSION_STALE"
