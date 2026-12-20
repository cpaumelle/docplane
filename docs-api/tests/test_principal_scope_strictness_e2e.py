"""A misspelt authorization field is refused over HTTP and creates no principal.

Without ``extra="forbid"`` the bootstrap route would drop ``write_scopes`` and issue a FULL contributor
named in the request. Requires the migrated disposable PostgreSQL.
"""
from __future__ import annotations

import os
from uuid import uuid4

import pytest

if not os.environ.get("DB_HOST"):
    pytest.skip("requires the migrated disposable PostgreSQL", allow_module_level=True)

os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "scope-strictness-bootstrap")

from fastapi.testclient import TestClient

from app.application import app
from app.db import get_conn

client = TestClient(app)
BOOTSTRAP = {"X-DocPlane-Bootstrap-Token": os.environ["DOCPLANE_BOOTSTRAP_TOKEN"]}
SCOPE = {"work_write": True, "page_path_prefixes": ["team-notes/"], "content_guard": "FINANCIAL_IDENTIFIERS"}


def _principals_named(name: str) -> int:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docplane.principals WHERE display_name = %s", (name,))
        return cur.fetchone()[0]


@pytest.mark.parametrize("label, body_extra", [
    ("top-level typo", {"write_scopes": SCOPE}),
    ("unknown role field", {"role": "CONTRIBUTOR"}),
    ("typo inside write_scope", {"write_scope": {**SCOPE, "content_guards": "FINANCIAL_IDENTIFIERS"}}),
    ("unknown grant inside write_scope", {"write_scope": {**SCOPE, "admin": True}}),
])
def test_unknown_field_is_422_and_creates_nothing(label, body_extra):
    name = "strict-" + uuid4().hex[:10]
    response = client.post("/api/v1/bootstrap/principals", headers=BOOTSTRAP,
                           json={"display_name": name, "principal_kind": "AGENT", **body_extra})
    assert response.status_code == 422, label + ": " + response.text
    assert any(item["type"] == "extra_forbidden" for item in response.json()["detail"]), label
    assert _principals_named(name) == 0, label


def test_legacy_and_scoped_bodies_still_issue_the_right_mode():
    legacy = "strict-legacy-" + uuid4().hex[:8]
    scoped = "strict-scoped-" + uuid4().hex[:8]
    a = client.post("/api/v1/bootstrap/principals", headers=BOOTSTRAP,
                    json={"display_name": legacy, "principal_kind": "AGENT", "metadata": {"owner": "ops"}})
    b = client.post("/api/v1/bootstrap/principals", headers=BOOTSTRAP,
                    json={"display_name": scoped, "principal_kind": "AGENT", "write_scope": SCOPE})
    assert a.status_code == 201 and b.status_code == 201, (a.text, b.text)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT display_name, authorization_mode FROM docplane.principals WHERE display_name = ANY(%s)", ([legacy, scoped],))
        modes = dict(cur.fetchall())
    assert modes == {legacy: "CONTRIBUTOR", scoped: "SCOPED_CONTRIBUTOR"}
