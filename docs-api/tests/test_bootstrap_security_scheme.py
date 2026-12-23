"""One OpenAPI security scheme for every operator-bootstrap operation (#57).

The bootstrap token used to be an optional header parameter on each of eleven
operations, so OpenAPI described them as unauthenticated and a missing token was
reported as an invalid one. They now share one APIKeyHeader scheme and one
dependency. HTTP 403 is retained; a missing token is told apart from a wrong one.
Everything here is synthetic and needs no database for the contract checks.
"""
from __future__ import annotations

import os
from uuid import uuid4

import pytest

os.environ.setdefault("DOCPLANE_EVENT_CURSOR_SECRET", "bootstrap-scheme-cursor-secret-0123456789")
os.environ.setdefault("DOCPLANE_BOOTSTRAP_TOKEN", "bootstrap-scheme-token")

from fastapi.testclient import TestClient

from app.application import app

client = TestClient(app)
HEADER = "X-DocPlane-Bootstrap-Token"
SCHEME = "DocPlaneBootstrapToken"
OPERATIONS_EXPECTED = 11


def _bootstrap_operations() -> list[tuple[str, str]]:
    spec = app.openapi()
    return sorted((method.upper(), path) for path, item in spec["paths"].items() if "/bootstrap/" in path
                  for method in item if method in {"get", "post", "put", "patch", "delete"})


def test_exactly_the_eleven_bootstrap_operations_exist():
    operations = _bootstrap_operations()
    assert len(operations) == OPERATIONS_EXPECTED, operations
    by_file = {"agent_api": 5, "model_api": 2, "work_inbox_api": 4}
    counted = {name: 0 for name in by_file}
    for route in app.routes:
        path = getattr(route, "path", "")
        if "/bootstrap/" in path:
            counted[route.endpoint.__module__.rsplit(".", 1)[-1]] += len(route.methods - {"HEAD", "OPTIONS"})
    assert counted == by_file


def test_every_bootstrap_operation_declares_the_shared_scheme_and_no_header_parameter():
    spec = app.openapi()
    scheme = spec["components"]["securitySchemes"][SCHEME]
    assert scheme["type"] == "apiKey" and scheme["in"] == "header" and scheme["name"] == HEADER
    for method, path in _bootstrap_operations():
        operation = spec["paths"][path][method.lower()]
        assert operation["security"] == [{SCHEME: []}], (method, path)
        assert all(p["name"] != HEADER for p in operation.get("parameters", [])), (method, path)
    # one shared definition, not one per operation
    assert [name for name in spec["components"]["securitySchemes"] if "ootstrap" in name] == [SCHEME]


def test_contributor_operations_do_not_declare_the_bootstrap_scheme():
    spec = app.openapi()
    for path, item in spec["paths"].items():
        if "/bootstrap/" in path:
            continue
        for method, operation in item.items():
            if isinstance(operation, dict):
                assert {SCHEME: []} not in operation.get("security", []), (method, path)


def _call(method: str, path: str, headers=None):
    # Bodies are deliberately empty: a valid bootstrap token must get past authentication and
    # then fail validation or lookup, so nothing is created or changed.
    return client.request(method, path.format(principal_id=uuid4(), token_id=uuid4(), artifact_id=uuid4(),
                                              initiative_id=uuid4()), headers=headers or {}, json={})


@pytest.mark.parametrize("method,path", _bootstrap_operations())
def test_missing_invalid_and_valid_credentials_are_told_apart(method, path):
    missing = _call(method, path)
    assert missing.status_code == 403
    assert missing.json()["detail"]["code"] == "BOOTSTRAP_TOKEN_REQUIRED"
    assert "remedy" in missing.json()["detail"]

    empty = _call(method, path, {HEADER: ""})
    assert (empty.status_code, empty.json()["detail"]["code"]) == (403, "BOOTSTRAP_TOKEN_REQUIRED")

    wrong = _call(method, path, {HEADER: "not-the-token"})
    assert wrong.status_code == 403 and wrong.json()["detail"]["code"] == "BOOTSTRAP_TOKEN_INVALID"

    bearer_only = _call(method, path, {"Authorization": "Bearer dp_not_a_bootstrap_token"})
    assert bearer_only.status_code == 403 and bearer_only.json()["detail"]["code"] == "BOOTSTRAP_TOKEN_REQUIRED"

    good = _call(method, path, {HEADER: os.environ["DOCPLANE_BOOTSTRAP_TOKEN"]})
    detail = good.json().get("detail") if good.headers.get("content-type", "").startswith("application/json") else None
    code = detail.get("code") if isinstance(detail, dict) else None  # a list is a body validation error
    assert code not in {"BOOTSTRAP_TOKEN_REQUIRED", "BOOTSTRAP_TOKEN_INVALID", "BOOTSTRAP_DISABLED"}, (good.status_code, good.text[:200])


def test_an_unconfigured_deployment_still_answers_503_before_anything_else(monkeypatch):
    monkeypatch.delenv("DOCPLANE_BOOTSTRAP_TOKEN")
    for method, path in _bootstrap_operations():
        for headers in ({}, {HEADER: "anything"}):
            response = _call(method, path, headers)
            assert response.status_code == 503 and response.json()["detail"]["code"] == "BOOTSTRAP_DISABLED", (method, path)


def test_authentication_is_decided_before_the_body_is_read():
    """A caller without the token learns nothing about the request schema."""
    response = client.post("/api/v1/bootstrap/principals", json={"unexpected": True})
    assert response.status_code == 403 and response.json()["detail"]["code"] == "BOOTSTRAP_TOKEN_REQUIRED"


def test_the_comparison_is_constant_time_and_the_token_is_never_echoed():
    token = os.environ["DOCPLANE_BOOTSTRAP_TOKEN"]
    response = client.post("/api/v1/bootstrap/principals", json={}, headers={HEADER: token + "x"})
    assert token not in response.text
    import inspect
    from app import agent_auth
    assert "compare_digest" in inspect.getsource(agent_auth.require_bootstrap_token)


def test_discovery_and_the_error_catalogue_document_the_codes():
    discovery = client.get("/.well-known/docplane.json").json()
    catalogue = discovery["errors"]
    for code in ("BOOTSTRAP_TOKEN_REQUIRED", "BOOTSTRAP_TOKEN_INVALID", "BOOTSTRAP_DISABLED"):
        assert code in catalogue and catalogue[code]["remedy"]
    assert SCHEME in str(discovery["authentication"]["token_acquisition"]["bootstrap_authentication"])
