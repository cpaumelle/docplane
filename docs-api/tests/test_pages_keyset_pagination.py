"""Keyset pagination of GET /api/v1/pages and GET /api/v1/redirects (#56).

The listing used to cut off silently at ``limit`` with no way to continue. It now
reports ``truncated`` and an opaque ``next_cursor`` (keyset on the unique path),
keeps ``count``/``total``/``limit``, and binds a continuation to the filters it was
issued under. Pages here are synthetic, in two throwaway workspaces, and removed
afterwards. Needs a migrated PostgreSQL.
"""
from __future__ import annotations

import hashlib
import os
from uuid import uuid4

import pytest

if not os.environ.get("DB_HOST"):
    pytest.skip("requires the migrated disposable PostgreSQL", allow_module_level=True)

os.environ.setdefault("DOCPLANE_EVENT_CURSOR_SECRET", "pagination-cursor-secret-0123456789abcdef")
os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "pagination-bootstrap")

from fastapi.testclient import TestClient

from app.application import app
from app.db import get_conn

client = TestClient(app)
RUN = uuid4().hex[:8]
BIG = 2150           # more than the 2000 maximum page size
SMALL = 5
BIG_WS, SMALL_WS = f"pg56-big-{RUN}", f"pg56-small-{RUN}"


def _auth() -> dict[str, str]:
    token = "dp_pg56_" + uuid4().hex
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.principals (display_name, principal_kind) VALUES (%s, 'AGENT') RETURNING principal_id::text",
                    ("pg56-" + RUN,))
        principal_id = cur.fetchone()[0]
        cur.execute("INSERT INTO docplane.api_tokens (principal_id, token_hash, token_prefix) VALUES (%s, %s, %s)",
                    (principal_id, hashlib.sha256(token.encode()).hexdigest(), token[:12]))
        conn.commit()
    return {"Authorization": "Bearer " + token}


AUTH = _auth()


def _seed(workspace_key: str, count: int, status: str) -> None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO docplane.workspaces (workspace_key, name, workspace_kind) VALUES (%s, %s, 'REFERENCE') "
                    "ON CONFLICT DO NOTHING", (workspace_key, workspace_key))
        cur.execute("SELECT workspace_id FROM docplane.workspaces WHERE workspace_key = %s", (workspace_key,))
        workspace_id = cur.fetchone()[0]
        cur.execute(
            """
            INSERT INTO docs.pages (path, title, nav_path, content, revision, workspace_id, status,
                                    publication_state, knowledge_class, updated_by)
            SELECT 'pg56/' || %(ws)s || '/p' || lpad(n::text, 5, '0') || '.md', 'P ' || n, 'Pg56/' || %(ws)s || '/' || n,
                   '# body', gen_random_uuid()::text, %(wid)s, %(status)s,
                   CASE WHEN %(status)s = 'active' THEN 'PUBLISHED' ELSE 'ARCHIVED' END, 'REFERENCE', 'pg56-test'
              FROM generate_series(1, %(count)s) AS n
            """,
            {"ws": workspace_key, "wid": workspace_id, "status": status, "count": count})
        conn.commit()


@pytest.fixture(scope="module", autouse=True)
def corpus():
    # archived pages keep the shared test database's active navigation untouched
    _seed(BIG_WS, BIG, "archived")
    _seed(SMALL_WS, SMALL, "archived")
    yield
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM docs.pages WHERE updated_by = 'pg56-test'")
        cur.execute("DELETE FROM docs.redirects WHERE updated_by = 'pg56-test'")
        cur.execute("DELETE FROM docplane.workspaces WHERE workspace_key IN (%s, %s)", (BIG_WS, SMALL_WS))
        conn.commit()


def _get(params: dict, path: str = "/api/v1/pages"):
    return client.get(path, params={k: v for k, v in params.items() if v is not None}, headers=AUTH)


def _walk(limit: int, **filters) -> list[dict]:
    """Follow next_cursor to the end, returning every response."""
    responses, cursor = [], None
    for _ in range(100):
        response = _get({**filters, "limit": limit, "cursor": cursor})
        assert response.status_code == 200, response.text
        body = response.json()
        responses.append(body)
        if not body["truncated"]:
            return responses
        cursor = body["next_cursor"]
        assert cursor
    raise AssertionError("walk did not terminate")


def _paths(responses):
    return [page["path"] for body in responses for page in body["pages"]]


def test_limits_and_the_existing_response_fields_are_preserved():
    parameters = {p["name"]: p for p in app.openapi()["paths"]["/api/v1/pages"]["get"]["parameters"]}
    assert parameters["limit"]["schema"]["default"] == 500
    assert parameters["limit"]["schema"]["maximum"] == 2000 and parameters["limit"]["schema"]["minimum"] == 1
    assert parameters["cursor"]["required"] is False
    assert _get({"limit": 2001}).status_code == 422 and _get({"limit": 0}).status_code == 422
    body = _get({"workspace_key": SMALL_WS, "status": "archived"}).json()
    assert {"pages", "count", "total", "limit", "truncated", "next_cursor", "pagination"} <= set(body)
    assert (body["count"], body["total"], body["limit"], body["pagination"]) == (SMALL, SMALL, 500, "keyset-v1")


def test_empty_results():
    body = _get({"path": f"pg56/none-{RUN}.md"}).json()
    assert (body["pages"], body["count"], body["total"], body["truncated"], body["next_cursor"]) == ([], 0, 0, False, None)
    empty_ws = _get({"workspace_key": f"no-such-{RUN}"}).json()
    assert empty_ws["total"] == 0 and empty_ws["truncated"] is False


def test_exact_limit_is_not_truncated_and_one_below_is():
    exact = _get({"workspace_key": SMALL_WS, "status": "archived", "limit": SMALL}).json()
    assert (exact["count"], exact["truncated"], exact["next_cursor"]) == (SMALL, False, None)
    below = _get({"workspace_key": SMALL_WS, "status": "archived", "limit": SMALL - 1}).json()
    assert (below["count"], below["total"], below["truncated"]) == (SMALL - 1, SMALL, True)
    assert below["next_cursor"]


def test_multiple_pages_and_the_final_continuation_page():
    responses = _walk(2, workspace_key=SMALL_WS, status="archived")
    assert [(r["count"], r["truncated"]) for r in responses] == [(2, True), (2, True), (1, False)]
    assert responses[-1]["next_cursor"] is None, "the final continuation page must not offer another cursor"
    assert all(r["total"] == SMALL for r in responses), "total is the full filtered count on every page"
    paths = _paths(responses)
    assert paths == sorted(paths) and len(set(paths)) == SMALL


def test_a_walk_returns_each_page_exactly_once_over_2000_pages():
    expected = sorted(f"pg56/{BIG_WS}/p{n:05d}.md" for n in range(1, BIG + 1))
    for limit in (2000, 500, 777):
        responses = _walk(limit, workspace_key=BIG_WS, status="archived")
        assert _paths(responses) == expected, f"limit={limit}"
        assert all(r["total"] == BIG for r in responses)
        assert all(r["limit"] == limit and r["count"] <= limit for r in responses)
        assert [r["truncated"] for r in responses][-1] is False
    two = _walk(2000, workspace_key=BIG_WS, status="archived")
    assert [r["count"] for r in two] == [2000, BIG - 2000]
    default = _walk(500, workspace_key=BIG_WS, status="archived")
    assert len(default) == 5


def test_a_continuation_keeps_its_filters_and_refuses_changed_ones():
    first = _get({"workspace_key": BIG_WS, "status": "archived", "limit": 3}).json()
    cursor = first["next_cursor"]
    ok = _get({"workspace_key": BIG_WS, "status": "archived", "limit": 3, "cursor": cursor})
    assert ok.status_code == 200
    assert ok.json()["pages"][0]["path"] > first["pages"][-1]["path"]
    assert all(page["workspace_key"] == BIG_WS and page["status"] == "archived" for page in ok.json()["pages"])
    for changed in ({"workspace_key": SMALL_WS, "status": "archived"}, {"workspace_key": BIG_WS, "status": "all"},
                    {"workspace_key": BIG_WS, "status": "archived", "path": "pg56/x.md"}, {"status": "archived"}):
        response = _get({**changed, "limit": 3, "cursor": cursor})
        assert response.status_code == 422, changed
        assert response.json()["detail"]["code"] == "PAGINATION_CURSOR_FILTER_MISMATCH"
    # a different limit on a continuation is allowed
    assert _get({"workspace_key": BIG_WS, "status": "archived", "limit": 7, "cursor": cursor}).status_code == 200


@pytest.mark.parametrize("cursor", ["not-a-cursor", "e30=", "!!!", "eyJ2IjoyfQ==", "A" * 10])
def test_malformed_cursors_are_refused(cursor):
    response = _get({"cursor": cursor})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "PAGINATION_CURSOR_INVALID"


def test_a_redirects_cursor_is_not_a_pages_cursor():
    redirects = _get({"limit": 1}, "/api/v1/redirects")
    assert redirects.status_code == 200
    first = _get({"workspace_key": SMALL_WS, "status": "archived", "limit": 1}).json()["next_cursor"]
    wrong = _get({"cursor": first}, "/api/v1/redirects")
    assert wrong.status_code == 422 and wrong.json()["detail"]["code"] == "PAGINATION_CURSOR_INVALID"


def test_redirects_use_the_same_convention():
    target = f"pg56/target-{RUN}.md"
    with get_conn() as conn:
        cur = conn.cursor()
        for n in range(7):
            cur.execute("INSERT INTO docs.redirects (from_path, to_path, updated_by) VALUES (%s, %s, 'pg56-test')",
                        (f"pg56/old-{RUN}-{n}.md", target))
        conn.commit()

    def walk(limit, **filters):
        out, cursor = [], None
        for _ in range(20):
            body = _get({**filters, "limit": limit, "cursor": cursor}, "/api/v1/redirects").json()
            out.append(body)
            if not body["truncated"]:
                return out
            cursor = body["next_cursor"]
        raise AssertionError("did not terminate")

    responses = walk(3, to_path=target)
    assert [(r["count"], r["truncated"]) for r in responses] == [(3, True), (3, True), (1, False)]
    assert responses[-1]["next_cursor"] is None and all(r["total"] == 7 for r in responses)
    sources = [item["from_path"] for r in responses for item in r["redirects"]]
    assert sources == sorted(sources) and len(set(sources)) == 7
    exact = walk(7, to_path=target)
    assert [(r["count"], r["truncated"]) for r in exact] == [(7, False)]
    empty = walk(5, to_path=f"pg56/absent-{RUN}.md")
    assert empty[0]["redirects"] == [] and empty[0]["truncated"] is False and empty[0]["total"] == 0
    first = _get({"to_path": target, "limit": 3}, "/api/v1/redirects").json()["next_cursor"]
    changed = _get({"limit": 3, "cursor": first}, "/api/v1/redirects")
    assert changed.status_code == 422 and changed.json()["detail"]["code"] == "PAGINATION_CURSOR_FILTER_MISMATCH"
