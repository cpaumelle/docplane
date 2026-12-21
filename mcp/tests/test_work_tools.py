"""Contract tests for the work-domain MCP tools.

The MCP surface must grow additively: the six document tools keep their
names, and the work tools register alongside them with domain-verb prefixes.
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import docs as docs_tools  # noqa: E402
from tools import work as work_tools  # noqa: E402


class RecordingMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def decorate(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorate


def test_work_tools_register_with_domain_prefix():
    mcp = RecordingMCP()
    work_tools.register(mcp)
    assert set(mcp.tools) == {
        "work_capture",
        "work_inbox",
        "work_triage",
        "work_list",
        "work_get",
        "work_note",
        "work_transition",
        "work_promote",
        "work_dispositions",
        "work_link",
        "work_brief",
        "work_update",
    }


def test_mcp_callers_can_supply_replayable_idempotency_keys():
    mcp = RecordingMCP()
    work_tools.register(mcp)
    import inspect

    for tool in ("work_capture", "work_note", "work_transition"):
        assert "idempotency_key" in inspect.signature(mcp.tools[tool]).parameters


def test_work_note_requires_uuid_and_returns_bounded_receipt(monkeypatch):
    calls = []
    initiative_id = str(uuid.uuid4())
    key = str(uuid.uuid4())

    def fake_request(method, path, *, body=None, idempotency_key=None):
        calls.append((method, path, body, idempotency_key))
        return 201, {
            "activity_id": str(uuid.uuid4()),
            "initiative_id": initiative_id,
            "activity_type": "OBSERVATION",
            "created_at": "2026-08-28T12:00:00Z",
            "author_principal_id": str(uuid.uuid4()),
            "body": "must not escape",
            "unknown": {"uncontrolled": True},
        }

    monkeypatch.setattr(work_tools, "_request", fake_request)
    mcp = RecordingMCP()
    work_tools.register(mcp)
    assert "error" in mcp.tools["work_note"](initiative_id, "evidence")
    assert calls == []
    result = mcp.tools["work_note"](
        initiative_id, "evidence", "OBSERVATION", key,
    )
    assert calls == [(
        "POST", f"/api/v1/initiatives/{initiative_id}/activities",
        {"activity_type": "OBSERVATION", "body": "evidence"}, key,
    )]
    assert set(result) == {
        "activity_id", "initiative_id", "activity_type", "created_at",
        "author_principal_id",
    }
    assert "body" not in result and "unknown" not in result


def test_work_note_errors_are_bounded(monkeypatch):
    initiative_id = str(uuid.uuid4())
    key = str(uuid.uuid4())
    secret = "must-never-be-returned"
    monkeypatch.setattr(
        work_tools, "_request",
        lambda *args, **kwargs: (422, {
            "detail": {"code": "ACTIVITY_BODY_SECRET_SHAPED", "raw": secret},
            "request": kwargs.get("body"),
        }),
    )
    mcp = RecordingMCP()
    work_tools.register(mcp)
    result = mcp.tools["work_note"](initiative_id, secret, "NOTE", key)
    assert result == {
        "error": "DocPlane activity append refused",
        "status_code": 422,
        "code": "ACTIVITY_BODY_SECRET_SHAPED",
    }
    assert secret not in repr(result)


def test_document_tool_names_survive_unchanged():
    mcp = RecordingMCP()
    docs_tools.register(mcp)
    assert {
        "search_docs",
        "read_doc",
        "read_doc_outline",
        "read_doc_section",
        "patch_doc",
        "list_docs",
        "know_classify_doc",
        "write_doc",
        "archive_doc",
        "resolve_concept",
    } <= set(mcp.tools)


def test_patch_doc_forwards_caller_revision_and_idempotency(monkeypatch):
    mcp = RecordingMCP()
    docs_tools.register(mcp)
    calls = []

    def fake_request(method, path, *, body=None, idempotency_key=None):
        calls.append((method, path, body, idempotency_key))
        if path.startswith("/api/v1/pages?"):
            return 200, {"pages": [{"resource_id": "page-1", "path": "x.md", "revision": "newer"}]}
        return 200, {"status": "PUBLISHED"}

    monkeypatch.setattr(docs_tools, "_request", fake_request)
    result = mcp.tools["patch_doc"](
        "x.md", "revision-from-earlier-read",
        [{"old_text": "before", "new_text": "after", "expected_occurrences": 1}],
        "fix wording", "stable-key",
    )
    assert result == {"status": "PUBLISHED"}
    mutation = calls[-1]
    assert mutation[1] == "/api/v1/pages/page-1/patch"
    assert mutation[2]["expected_revision"] == "revision-from-earlier-read"
    assert mutation[3] == "stable-key"


def test_know_classify_tool_wraps_trust_verb_and_converges(monkeypatch):
    mcp = RecordingMCP()
    docs_tools.register(mcp)
    calls = []

    def fake_request(method, path, *, body=None, idempotency_key=None):
        calls.append((method, path, body, idempotency_key))
        if path.startswith("/api/v1/pages?"):
            return 200, {"pages": [{"resource_id": "page-1", "path": "operations/x.md"}]}
        if path.endswith("/trust"):
            return 200, {
                "resource_id": "page-1", "path": "operations/x.md", "metadata_version": 4,
                "workspace_id": "workspace-1", "publication_state": "PUBLISHED",
                "knowledge_class": None, "criticality": "NORMAL", "owner_principal_id": None,
                "review_due_at": None, "provenance": "AUTHORED",
            }
        return 200, {"knowledge_class": body["knowledge_class"], "metadata_version": 5}

    monkeypatch.setattr(docs_tools, "_request", fake_request)
    result = mcp.tools["know_classify_doc"]("operations/x.md", "OPERATION", "curated", "stable-key")
    assert result["knowledge_class"] == "OPERATION"
    mutation = calls[-1]
    assert mutation[0:2] == ("POST", "/api/v1/pages/page-1/classification")
    assert mutation[2]["expected_metadata_version"] == 4
    assert mutation[2]["reason"] == "curated (from MCP)"
    assert mutation[3] == "stable-key"


def test_know_classify_tool_rejects_unknown_class_before_api_calls(monkeypatch):
    monkeypatch.setattr(docs_tools, "_request", lambda *args, **kwargs: pytest.fail("API called"))
    mcp = RecordingMCP()
    docs_tools.register(mcp)
    result = mcp.tools["know_classify_doc"]("x.md", "TYPO", "reason")
    assert result["error"] == "unknown knowledge_class"


def test_work_capture_is_zero_decision_and_guards_kind():
    mcp = RecordingMCP()
    work_tools.register(mcp)
    result = mcp.tools["work_capture"]("an idea", kind="WRONG")
    assert "error" in result
    triage = mcp.tools["work_triage"]("id", "explode")
    assert "error" in triage
    attach = mcp.tools["work_triage"]("id", "attach")
    assert "error" in attach


def test_work_brief_reads_the_brief_route(monkeypatch):
    calls = []
    initiative_id = str(uuid.uuid4())

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return 200, {"context_token": "a" * 64}

    monkeypatch.setattr(work_tools, "_request", fake_request)
    mcp = RecordingMCP()
    work_tools.register(mcp)
    assert mcp.tools["work_brief"](initiative_id) == {"context_token": "a" * 64}
    assert calls == [("GET", f"/api/v1/initiatives/{initiative_id}/brief", {})]
    assert mcp.tools["work_brief"]("not-a-uuid") == {"error": "initiative_id must be a UUID"}


def _change():
    return [{"item": {"item_id": "X-1", "title": "t", "state": "OPEN", "stance": "ACTIVE", "reason": "r",
                      "next_action": "n", "references": [{"reference_type": "PR", "reference_id": "o/r#1"}]}}]


def test_work_update_posts_to_updates_with_the_callers_key(monkeypatch):
    calls = []
    initiative_id, key = str(uuid.uuid4()), str(uuid.uuid4())

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return 201, {"activity_id": "a", "changed_item_ids": ["X-1"]}

    monkeypatch.setattr(work_tools, "_request", fake_request)
    mcp = RecordingMCP()
    work_tools.register(mcp)
    result = mcp.tools["work_update"](initiative_id, "b" * 64, "s", "agent", _change(), key)
    assert result == {"activity_id": "a", "changed_item_ids": ["X-1"]}
    method, path, kwargs = calls[0]
    assert (method, path) == ("POST", f"/api/v1/initiatives/{initiative_id}/updates")
    assert kwargs["idempotency_key"] == key
    assert kwargs["body"] == {"expected_context": "b" * 64, "summary": "s", "reported_producer": "agent",
                              "changes": _change()}


def test_work_update_validates_before_calling(monkeypatch):
    monkeypatch.setattr(work_tools, "_request", lambda *a, **k: pytest.fail("API called"))
    mcp = RecordingMCP()
    work_tools.register(mcp)
    good = str(uuid.uuid4())
    assert "error" in mcp.tools["work_update"]("x", "b" * 64, "s", "p", _change(), good)
    assert "error" in mcp.tools["work_update"](good, "b" * 64, "s", "p", _change(), "")
    assert "error" in mcp.tools["work_update"](good, "b" * 64, "s", "p", [], str(uuid.uuid4()))


def test_work_update_refusal_returns_codes_never_submitted_text(monkeypatch):
    secret = "ZZ-SENTINEL-TEXT"
    detail = {"code": "CONTENT_GUARD_REFUSED", "guard": "G", "rule": "decimal_amount", "field": "/summary",
              "echo": secret}

    monkeypatch.setattr(work_tools, "_request", lambda *a, **k: (422, {"detail": detail}))
    mcp = RecordingMCP()
    work_tools.register(mcp)
    result = mcp.tools["work_update"](str(uuid.uuid4()), "b" * 64, secret, "p", _change(), str(uuid.uuid4()))
    assert result == {"error": "DocPlane work update refused", "status_code": 422, "code": "CONTENT_GUARD_REFUSED",
                      "rule": "decimal_amount", "guard": "G", "field": "/summary"}
    assert secret not in repr(result)
