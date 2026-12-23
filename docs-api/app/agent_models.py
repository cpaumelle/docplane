from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from app.model_models import GeneratedOwnershipPlan


def _safe_page_prefix(value: str | None) -> str | None:
    if value is None:
        return value
    parts = value.rstrip("/").split("/")
    if (
        value.startswith("/") or not value.endswith("/") or "//" in value
        or any(not part or part in {".", ".."} for part in parts)
        or any(not part.isascii() or not all(char.isalnum() or char in "_.-" for char in part) for part in parts)
    ):
        raise ValueError("page_path_prefix must be a safe relative directory ending in '/'")
    return value


class PrincipalArtifactScope(BaseModel):
    # Authorization input is closed: an unknown or misspelt field must be refused, never dropped.
    model_config = ConfigDict(extra="forbid")

    artifact_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,126}$")
    operation: Literal["GENERATE", "OBSERVE"]
    source_entity_key: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_.-]{0,126}$")
    observation_kind: Literal["FRESHNESS_CHECK", "GENERATION"] | None = None
    page_path_prefix: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("page_path_prefix")
    @classmethod
    def safe_page_prefix(cls, value: str | None) -> str | None:
        return _safe_page_prefix(value)

    @model_validator(mode="after")
    def operation_fields(self):
        if self.operation == "GENERATE":
            if self.source_entity_key is None or self.observation_kind is not None or self.page_path_prefix is None:
                raise ValueError("GENERATE requires source_entity_key and page_path_prefix and forbids observation_kind")
        elif self.source_entity_key is not None or self.observation_kind is None or self.page_path_prefix is not None:
            raise ValueError("OBSERVE requires observation_kind and forbids source_entity_key and page_path_prefix")
        return self


class PrincipalWriteScope(BaseModel):
    """Opt-in SCOPED_CONTRIBUTOR authorization: read everything, write only here."""
    model_config = ConfigDict(extra="forbid")

    work_write: bool = False
    page_path_prefixes: list[str] = Field(default_factory=list, max_length=32)
    content_guard: Literal["FINANCIAL_IDENTIFIERS"] | None = None

    @field_validator("page_path_prefixes")
    @classmethod
    def safe_prefixes(cls, values: list[str]) -> list[str]:
        for value in values:
            _safe_page_prefix(value)
        if len(set(values)) != len(values):
            raise ValueError("page_path_prefixes must be unique")
        return values

    @model_validator(mode="after")
    def grants_something(self):
        if not self.work_write and not self.page_path_prefixes:
            raise ValueError("write_scope must grant work_write or at least one page_path_prefix")
        return self


class PrincipalCreate(BaseModel):
    # A misspelt scope field (``write_scopes``) would otherwise be ignored and issue a FULL
    # contributor. Reject unknown fields so a typo can never widen a principal.
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=200)
    principal_kind: Literal["HUMAN", "AGENT", "AUTOMATION"] = "HUMAN"
    expires_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Omitted means the existing full contributor role. Supplying scopes opts
    # the principal into server-enforced, artifact-bound write authorization.
    artifact_scopes: list[PrincipalArtifactScope] | None = Field(default=None, min_length=1, max_length=32)
    # Supplying a write scope makes the principal a SCOPED_CONTRIBUTOR.
    write_scope: PrincipalWriteScope | None = None
    # true makes the principal READ_ONLY. Omitted or false keeps the existing mode.
    # Non-nullable: an explicit null is refused like any other non-boolean.
    read_only: StrictBool = False

    @model_validator(mode="after")
    def scopes_require_automation(self):
        if self.read_only and (self.write_scope is not None or self.artifact_scopes is not None):
            raise ValueError("read_only cannot be combined with write_scope or artifact_scopes")
        if self.write_scope is not None and self.artifact_scopes is not None:
            raise ValueError("write_scope and artifact_scopes are mutually exclusive")
        if self.write_scope is not None and self.principal_kind not in {"AGENT", "AUTOMATION"}:
            raise ValueError("write_scope is only valid for AGENT or AUTOMATION principals")
        if self.artifact_scopes is not None and self.principal_kind != "AUTOMATION":
            raise ValueError("artifact_scopes are only valid for AUTOMATION principals")
        if self.artifact_scopes is not None:
            unique = {(s.artifact_key, s.operation) for s in self.artifact_scopes}
            if len(unique) != len(self.artifact_scopes):
                raise ValueError("artifact_scopes must be unique by artifact_key and operation")
        return self


class PrincipalToken(BaseModel):
    principal_id: UUID
    display_name: str
    principal_kind: str
    role: Literal["CONTRIBUTOR", "READ_ONLY"] = "CONTRIBUTOR"
    authorization_mode: str = "CONTRIBUTOR"
    token: str
    token_prefix: str
    expires_at: datetime | None


class PrincipalTokenIssue(BaseModel):
    description: str = Field(min_length=1, max_length=500)
    expires_at: datetime | None = None

    @field_validator("description")
    @classmethod
    def description_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("description must not be blank")
        return value.strip()

    @field_validator("expires_at")
    @classmethod
    def expiry_is_future(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expires_at must include a timezone")
        normalized = value.astimezone(timezone.utc)
        if normalized <= datetime.now(timezone.utc):
            raise ValueError("expires_at must be in the future")
        return normalized


class PrincipalTokenMetadata(BaseModel):
    token_id: UUID
    token_prefix: str
    description: str | None
    issued_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    status: Literal["ACTIVE", "EXPIRED", "REVOKED"]


class PrincipalTokenIssueResponse(PrincipalTokenMetadata):
    principal_id: UUID
    read_only: bool = False
    token: str | None = None
    bearer_returned: bool
    replayed: bool


class PrincipalTokenListResponse(BaseModel):
    principal_id: UUID
    display_name: str
    principal_kind: str
    principal_status: str
    tokens: list[PrincipalTokenMetadata]
    count: int
    truncated: bool


class PrincipalTokenRevokeResponse(PrincipalTokenMetadata):
    principal_id: UUID
    replayed: bool


class SelfIssueRequest(BaseModel):
    # Closed input: a misspelt ``read_only`` must be refused, never dropped, or the
    # caller would silently receive a full contributor token.
    model_config = ConfigDict(extra="forbid")

    read_only: StrictBool = False
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    client_context: str | None = Field(default=None, min_length=1, max_length=500)


class SelfIssuedPrincipalToken(PrincipalToken):
    access_profile: Literal["private_fabric"]
    issued_via: Literal["fabric_reachability"]


class ChangeCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    purpose: str = Field(min_length=1, max_length=4000)
    workspace_key: str = Field(default="reference", pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    base_state_identity: str | None = Field(default=None, max_length=256)
    generated_ownership_plan: GeneratedOwnershipPlan | None = None


_OPERATION_TYPES = {
    "CREATE_PAGE",
    "REPLACE_DOCUMENT",
    "PATCH_TEXT",
    "PATCH_METADATA",
    "REPLACE_SECTION",
    "INSERT_BEFORE_HEADING",
    "INSERT_AFTER_HEADING",
    "MOVE_PAGE",
    "REPARENT_NAV",
    "ARCHIVE_PAGE",
    "RESTORE_PAGE",
    "ADD_REDIRECT",
    "REMOVE_REDIRECT",
    "REORDER_SECTIONS",
}


class ChangeOperationCreate(BaseModel):
    operation_type: str = Field(json_schema_extra={"enum": sorted(_OPERATION_TYPES)})
    page_resource_id: UUID | None = None
    expected_revision: str | None = Field(default=None, max_length=200)
    expected_section_hash: str | None = Field(default=None, max_length=128)
    payload: dict[str, Any]
    sequence: int | None = Field(default=None, ge=0)

    @field_validator("operation_type")
    @classmethod
    def operation_known(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in _OPERATION_TYPES:
            raise ValueError("unsupported operation_type")
        return normalized

    @model_validator(mode="after")
    def exact_binding(self):
        unbound = {"CREATE_PAGE", "ADD_REDIRECT", "REMOVE_REDIRECT", "REORDER_SECTIONS"}
        if self.operation_type not in unbound:
            if self.page_resource_id is None:
                raise ValueError("page_resource_id is required")
            if not self.expected_revision:
                raise ValueError("expected_revision is required")
        if self.operation_type in {"REPLACE_SECTION", "INSERT_BEFORE_HEADING", "INSERT_AFTER_HEADING"} and not self.expected_section_hash:
            raise ValueError("expected_section_hash is required for bounded section edits")
        return self


class PageReplaceRequest(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=200)
    content: str
    title: str | None = Field(default=None, min_length=1, max_length=300)
    nav_path: str | None = Field(default=None, min_length=1, max_length=1000)
    purpose: str = Field(default="Replace a page through the audited agent shortcut", min_length=1, max_length=4000)


class TextPatchEdit(BaseModel):
    old_text: str = Field(min_length=1, max_length=262144)
    new_text: str = Field(max_length=262144)
    expected_occurrences: int = Field(default=1, ge=1, le=100)

    @model_validator(mode="after")
    def changes_text(self):
        if self.old_text == self.new_text:
            raise ValueError("old_text and new_text must differ")
        return self


class PagePatchRequest(BaseModel):
    expected_revision: str = Field(min_length=1, max_length=200)
    edits: list[TextPatchEdit] = Field(min_length=1, max_length=100)
    purpose: str = Field(default="Patch a page through the audited agent shortcut", min_length=1, max_length=4000)

    @model_validator(mode="after")
    def bounded_payload(self):
        total = sum(len(edit.old_text) + len(edit.new_text) for edit in self.edits)
        if total > 1048576:
            raise ValueError("combined patch text exceeds 1 MiB")
        return self


class ChangeAbandonRequest(BaseModel):
    reason: str = Field(default="Abandoned by contributor", min_length=1, max_length=4000)


class ChangeCommentCreate(BaseModel):
    body: str = Field(min_length=1, max_length=10000)


class RollbackRequest(BaseModel):
    target_revision: str = Field(min_length=1, max_length=200)
    expected_revision: str = Field(min_length=1, max_length=200)
    purpose: str = Field(default="Restore a prior audited page version", min_length=1, max_length=4000)
