"""Unknown principal and write-scope fields are refused, never ignored.

Authorization input must be closed. If an unknown field were dropped, a typo such as
``write_scopes`` (for ``write_scope``) or ``content_guards`` would silently issue a broader
principal than the operator asked for. These tests need no database.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.agent_models import PrincipalArtifactScope, PrincipalCreate, PrincipalWriteScope

GOOD_SCOPE = {"work_write": True, "page_path_prefixes": ["team-notes/"], "content_guard": "FINANCIAL_IDENTIFIERS"}


def _error_fields(exc: ValidationError) -> set[tuple]:
    return {tuple(e["loc"]) for e in exc.errors() if e["type"] == "extra_forbidden"}


@pytest.mark.parametrize("body, location", [
    # top level: the dangerous one, a misspelt scope silently becomes a full contributor
    ({"display_name": "a", "principal_kind": "AGENT", "write_scopes": GOOD_SCOPE}, ("write_scopes",)),
    ({"display_name": "a", "principal_kind": "AGENT", "role": "CONTRIBUTOR"}, ("role",)),
    ({"display_name": "a", "principal_kind": "AGENT", "artifact_scope": []}, ("artifact_scope",)),
    # inside write_scope: a misspelt restriction silently disappears
    ({"display_name": "a", "principal_kind": "AGENT", "write_scope": {**GOOD_SCOPE, "content_guards": "FINANCIAL_IDENTIFIERS"}}, ("write_scope", "content_guards")),
    ({"display_name": "a", "principal_kind": "AGENT", "write_scope": {**GOOD_SCOPE, "page_path_prefix": "x/"}}, ("write_scope", "page_path_prefix")),
    ({"display_name": "a", "principal_kind": "AGENT", "write_scope": {**GOOD_SCOPE, "work_writes": True}}, ("write_scope", "work_writes")),
    ({"display_name": "a", "principal_kind": "AGENT", "write_scope": {**GOOD_SCOPE, "admin": True}}, ("write_scope", "admin")),
    # inside an artifact scope
    ({"display_name": "a", "principal_kind": "AUTOMATION", "artifact_scopes": [
        {"artifact_key": "x", "operation": "OBSERVE", "source_entity_key": "s", "observation_kind": "k", "extra_grant": 1}]}, ("artifact_scopes", 0, "extra_grant")),
])
def test_unknown_fields_are_refused_at_their_exact_location(body, location):
    with pytest.raises(ValidationError) as caught:
        PrincipalCreate.model_validate(body)
    assert location in _error_fields(caught.value)


def test_unknown_write_scope_field_alone_does_not_validate():
    with pytest.raises(ValidationError):
        PrincipalWriteScope.model_validate({**GOOD_SCOPE, "typo": 1})
    with pytest.raises(ValidationError):
        PrincipalArtifactScope.model_validate({"artifact_key": "x", "operation": "GENERATE", "extra": 1})


@pytest.mark.parametrize("body", [
    {"display_name": "legacy human"},
    {"display_name": "legacy agent", "principal_kind": "AGENT", "metadata": {"owner": "ops"}},
    {"display_name": "legacy with expiry", "principal_kind": "HUMAN", "expires_at": "2030-01-01T00:00:00Z"},
    {"display_name": "scoped", "principal_kind": "AGENT", "write_scope": GOOD_SCOPE},
    {"display_name": "work only", "principal_kind": "AUTOMATION", "write_scope": {"work_write": True}},
    {"display_name": "pages only", "principal_kind": "AGENT", "write_scope": {"page_path_prefixes": ["a/", "b/c/"]}},
])
def test_existing_and_valid_bodies_still_accepted(body):
    request = PrincipalCreate.model_validate(body)
    assert request.display_name == body["display_name"]


def test_metadata_remains_free_form():
    # metadata is deliberately an open object; strictness applies to authorization fields only
    request = PrincipalCreate.model_validate({"display_name": "m", "metadata": {"anything": {"goes": [1, 2]}}})
    assert request.metadata == {"anything": {"goes": [1, 2]}}


def test_scope_grants_nothing_is_still_refused():
    with pytest.raises(ValidationError):
        PrincipalWriteScope.model_validate({"work_write": False, "page_path_prefixes": []})
