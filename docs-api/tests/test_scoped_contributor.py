"""SCOPED_CONTRIBUTOR: route allowlist, path scope and principal creation rules."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from app import agent_auth
from app.agent_auth import NO_WRITE_SCOPE, Principal, WriteScope
from app.agent_models import PrincipalCreate
from app.write_scope import path_in_scope, require_scoped_operation

ID = "00000000-0000-0000-0000-000000000001"
SCOPE = WriteScope(work_write=True, page_path_prefixes=("team-notes/",), content_guard=None)


def _request(method: str, path: str) -> Request:
    return Request({
        "type": "http", "method": method, "path": path, "headers": [], "query_string": b"",
        "server": ("test", 443), "scheme": "https", "client": ("127.0.0.1", 1234),
    })


def _principal(scope=SCOPE):
    return Principal("p-1", "AGENT", "scoped", "t-1", authorization_mode="SCOPED_CONTRIBUTOR", write_scope=scope)


ALLOWED = [
    ("GET", "/api/v1/pages"),
    ("GET", f"/api/v1/initiatives/{ID}/brief"),
    ("POST", f"/api/v1/initiatives/{ID}/updates"),
    ("POST", f"/api/v1/initiatives/{ID}/activities"),
    ("POST", "/api/v1/work/captures"),
    ("POST", "/api/v1/changes"),
    ("POST", f"/api/v1/changes/{ID}/operations"),
    ("POST", f"/api/v1/changes/{ID}/validate"),
    ("POST", f"/api/v1/changes/{ID}/publish"),
    ("POST", f"/api/v1/changes/{ID}/abandon"),
    ("POST", f"/api/v1/pages/{ID}/replace"),
    ("POST", f"/api/v1/pages/{ID}/patch"),
]

DENIED = [
    ("POST", "/api/v1/initiatives"),
    ("POST", f"/api/v1/initiatives/{ID}/transition"),
    ("PUT", f"/api/v1/initiatives/{ID}/dispositions"),
    ("POST", f"/api/v1/work/captures/{ID}/promote"),
    ("POST", f"/api/v1/work/captures/{ID}/discard"),
    ("POST", "/api/v1/workspaces"),
    ("POST", f"/api/v1/pages/{ID}/rollback"),
    ("POST", f"/api/v1/pages/{ID}/classification"),
    ("POST", "/api/v1/events/batch"),
    ("POST", "/api/v1/publication/retry"),
    ("POST", "/api/v1/model/entities"),
    ("POST", "/api/v1/reorganisation/plans"),
    ("POST", f"/api/v1/reorganisation/plans/{ID}/abandon"),
    ("POST", "/api/v1/observations"),
    ("DELETE", f"/api/v1/changes/{ID}"),
]


@pytest.mark.parametrize(("method", "path"), ALLOWED)
def test_allowed_routes(monkeypatch, method, path):
    monkeypatch.setattr(agent_auth, "authenticate", lambda _a: _principal())
    assert agent_auth.require_contributor(_request(method, path), authorization="Bearer x").principal_id == "p-1"


@pytest.mark.parametrize(("method", "path"), DENIED)
def test_denied_routes(monkeypatch, method, path):
    monkeypatch.setattr(agent_auth, "authenticate", lambda _a: _principal())
    with pytest.raises(HTTPException) as denied:
        agent_auth.require_contributor(_request(method, path), authorization="Bearer x")
    assert denied.value.status_code == 403
    assert denied.value.detail["code"] == "PRINCIPAL_WRITE_SCOPE_DENIED"


def test_work_only_scope_cannot_author_pages(monkeypatch):
    monkeypatch.setattr(agent_auth, "authenticate", lambda _a: _principal(WriteScope(True, (), None)))
    with pytest.raises(HTTPException):
        agent_auth.require_contributor(_request("POST", "/api/v1/changes"), authorization="Bearer x")


def test_page_only_scope_cannot_write_work(monkeypatch):
    monkeypatch.setattr(agent_auth, "authenticate", lambda _a: _principal(WriteScope(False, ("team-notes/",), None)))
    with pytest.raises(HTTPException):
        agent_auth.require_contributor(_request("POST", "/api/v1/work/captures"), authorization="Bearer x")


def test_missing_scope_row_writes_nothing(monkeypatch):
    monkeypatch.setattr(agent_auth, "authenticate", lambda _a: _principal(NO_WRITE_SCOPE))
    with pytest.raises(HTTPException):
        agent_auth.require_contributor(_request("POST", "/api/v1/work/captures"), authorization="Bearer x")
    assert agent_auth.require_contributor(_request("GET", "/api/v1/pages"), authorization="Bearer x")


@pytest.mark.parametrize(("path", "ok"), [
    ("team-notes/a.md", True),
    ("team-notes/sub/b.md", True),
    ("team-notesx/a.md", False),
    ("other/a.md", False),
    ("team-notes/../other/a.md", False),
    ("/team-notes/a.md", False),
    ("team-notes//a.md", False),
    (None, False),
])
def test_path_in_scope(path, ok):
    assert path_in_scope(path, ("team-notes/",)) is ok


@pytest.mark.parametrize("operation_type", ["MOVE_PAGE", "ARCHIVE_PAGE", "RESTORE_PAGE", "PATCH_METADATA", "ADD_REDIRECT", "REPARENT_NAV"])
def test_structural_operations_are_refused(operation_type):
    with pytest.raises(HTTPException) as denied:
        require_scoped_operation(None, _principal(), operation_type, None, {"path": "team-notes/a.md"})
    assert denied.value.detail["code"] == "PRINCIPAL_CHANGE_OPERATION_DENIED"


def test_create_outside_prefix_is_refused():
    with pytest.raises(HTTPException) as denied:
        require_scoped_operation(None, _principal(), "CREATE_PAGE", None, {"path": "other/a.md"})
    assert denied.value.detail["code"] == "PRINCIPAL_PAGE_PATH_SCOPE_DENIED"
    require_scoped_operation(None, _principal(), "CREATE_PAGE", None, {"path": "team-notes/a.md"})


def test_full_contributor_is_unaffected():
    plain = Principal("p-2", "AGENT", "plain", "t-2")
    require_scoped_operation(None, plain, "MOVE_PAGE", None, {"path": "anywhere.md"})


def test_principal_create_rules():
    ok = PrincipalCreate(display_name="x", principal_kind="AGENT",
                         write_scope={"work_write": True, "page_path_prefixes": ["team-notes/"],
                                      "content_guard": "FINANCIAL_IDENTIFIERS"})
    assert ok.write_scope.page_path_prefixes == ["team-notes/"]
    for bad in (
        {"display_name": "x", "principal_kind": "HUMAN", "write_scope": {"work_write": True}},
        {"display_name": "x", "principal_kind": "AGENT", "write_scope": {"work_write": False}},
        {"display_name": "x", "principal_kind": "AGENT", "write_scope": {"page_path_prefixes": ["../x/"]}},
        {"display_name": "x", "principal_kind": "AGENT", "write_scope": {"page_path_prefixes": ["x"]}},
        {"display_name": "x", "principal_kind": "AGENT", "write_scope": {"work_write": True, "content_guard": "OTHER"}},
        {"display_name": "x", "principal_kind": "AUTOMATION", "write_scope": {"work_write": True},
         "artifact_scopes": [{"artifact_key": "a", "operation": "OBSERVE", "observation_kind": "GENERATION"}]},
    ):
        with pytest.raises(ValidationError):
            PrincipalCreate(**bad)
