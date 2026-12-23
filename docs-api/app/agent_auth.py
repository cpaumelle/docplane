"""Named-principal authentication for DocPlane.

Every active principal is a contributor, optionally narrowed by a server-enforced
scope (SCOPED_AUTOMATION, WORK_COLLABORATOR, SCOPED_CONTRIBUTOR) or reduced to
reads only (READ_ONLY). Workspaces classify state and never
partition authoring rights. The bootstrap credential exists only to issue or
revoke named principals.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Header, HTTPException, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.db import get_conn


_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="DocPlaneBearer",
    description="Individual DocPlane contributor token: Authorization: Bearer <token>",
)


@dataclass(frozen=True)
class ArtifactScope:
    artifact_key: str
    operation: str
    source_entity_key: str | None
    observation_kind: str | None
    page_path_prefix: str | None


@dataclass(frozen=True)
class WriteScope:
    """Write scope of a SCOPED_CONTRIBUTOR principal (reads are unrestricted)."""
    work_write: bool
    page_path_prefixes: tuple[str, ...]
    content_guard: str | None


# A SCOPED_CONTRIBUTOR with no scope row may write nothing.
NO_WRITE_SCOPE = WriteScope(work_write=False, page_path_prefixes=(), content_guard=None)


@dataclass(frozen=True)
class Principal:
    principal_id: str
    principal_kind: str
    display_name: str
    token_id: str
    artifact_scopes: tuple[ArtifactScope, ...] | None = None
    authorization_mode: str = 'CONTRIBUTOR'
    write_scope: WriteScope | None = None

    @property
    def read_only(self) -> bool:
        return self.authorization_mode == "READ_ONLY"

    @property
    def role(self) -> str:
        return "READ_ONLY" if self.read_only else "CONTRIBUTOR"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token() -> tuple[str, str, str]:
    clear = "dp_" + secrets.token_urlsafe(36)
    return clear, hash_token(clear), clear[:12]


# A READ_ONLY principal is live as 'ACTIVE_READ_ONLY', never 'ACTIVE' (migration 024
# enforces this). An API that predates READ_ONLY authenticates only status 'ACTIVE' and
# would treat the unknown mode as a full contributor, so after a rollback it reads every
# read-only principal as inactive and refuses all of its tokens.
ACTIVE_STATUSES = frozenset({"ACTIVE", "ACTIVE_READ_ONLY"})


def _bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(
            status_code=401,
            detail={"code": "AUTH_REQUIRED", "message": "Authorization: Bearer token is required"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail={"code": "AUTH_SCHEME_INVALID", "message": "use Authorization: Bearer <token>"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token.strip()


def authenticate(authorization: str | None) -> Principal:
    digest = hash_token(_bearer_token(authorization))
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT p.principal_id::text, p.principal_kind, p.display_name,
                   t.token_id::text, t.expires_at, t.revoked_at, p.status,
                   p.authorization_mode
              FROM docplane.api_tokens t
              JOIN docplane.principals p ON p.principal_id = t.principal_id
             WHERE t.token_hash = %s
            """,
            (digest,),
        )
        row = cur.fetchone()
        if row is not None:
            cur.execute(
                "UPDATE docplane.api_tokens SET last_used_at = now() WHERE token_id = %s",
                (row[3],),
            )
            cur.execute(
                """
                SELECT artifact_key, operation, source_entity_key, observation_kind, page_path_prefix
                  FROM docplane.principal_artifact_scopes
                 WHERE principal_id = %s
                 ORDER BY artifact_key, operation
                """,
                (row[0],),
            )
            scope_rows = cur.fetchall()
            write_row = None
            if row[7] == "SCOPED_CONTRIBUTOR":
                cur.execute(
                    """
                    SELECT work_write, page_path_prefixes, content_guard
                      FROM docplane.principal_write_scopes
                     WHERE principal_id = %s
                    """,
                    (row[0],),
                )
                write_row = cur.fetchone()
            conn.commit()
        else:
            scope_rows = []
            write_row = None
    if row is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "AUTH_TOKEN_INVALID", "message": "bearer token is invalid"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    principal_id, kind, display_name, token_id, expires_at, revoked_at, status, authorization_mode = row
    if revoked_at is not None or status not in ACTIVE_STATUSES:
        raise HTTPException(
            status_code=403,
            detail={"code": "AUTH_PRINCIPAL_INACTIVE", "message": "principal or token is inactive"},
        )
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        raise HTTPException(
            status_code=401,
            detail={"code": "AUTH_TOKEN_EXPIRED", "message": "bearer token has expired"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    scopes = (
        tuple(ArtifactScope(*scope_row) for scope_row in scope_rows)
        if authorization_mode == "SCOPED_AUTOMATION"
        else None
    )
    write_scope = None
    if authorization_mode == "SCOPED_CONTRIBUTOR":
        write_scope = (
            WriteScope(bool(write_row[0]), tuple(write_row[1] or ()), write_row[2])
            if write_row is not None
            else NO_WRITE_SCOPE
        )
    return Principal(
        principal_id=principal_id,
        principal_kind=kind,
        display_name=display_name,
        token_id=token_id,
        artifact_scopes=scopes,
        authorization_mode=authorization_mode,
        write_scope=write_scope,
    )


def _scoped_write_route_allowed(request: Request) -> bool:
    method = request.method.upper()
    path = request.url.path
    if method == "POST":
        return (
            path in {
                "/api/v1/model/artifacts", "/api/v1/changes",
                "/api/v1/model/entities", "/api/v1/observations",
            }
            or re.fullmatch(
                r"/api/v1/model/entities/[0-9a-fA-F-]+/links", path
            ) is not None
            or re.fullmatch(
                r"/api/v1/changes/[0-9a-fA-F-]+/(?:operations|validate|publish)", path
            ) is not None
        )
    if method == "PUT":
        return re.fullmatch(
            r"/api/v1/model/(?:artifacts/[0-9a-fA-F-]+/(?:projection|targets)|entities/[0-9a-fA-F-]+/page-links/catalogues)",
            path,
        ) is not None
    return method in {"GET", "HEAD", "OPTIONS"}


_UUID = r"[0-9a-fA-F-]+"
# WORK contributions a SCOPED_CONTRIBUTOR with work_write may make: named item
# updates, activities and new captures. Initiative creation, transitions,
# dispositions, links and capture triage stay with full contributors.
_WORK_WRITE_ROUTES = (
    rf"/api/v1/initiatives/{_UUID}/updates",
    rf"/api/v1/initiatives/{_UUID}/activities",
    r"/api/v1/work/captures",
)
# Page authoring routes. The target path of every operation is checked against
# the principal's prefixes when the operation is added and again at validate
# and publish (app.write_scope).
_PAGE_WRITE_ROUTES = (
    r"/api/v1/changes",
    rf"/api/v1/changes/{_UUID}/(?:operations|validate|publish|abandon)",
    rf"/api/v1/pages/{_UUID}/(?:replace|patch)",
)


def scoped_contributor_route_allowed(request: Request, scope: WriteScope) -> bool:
    method = request.method.upper()
    if method in {"GET", "HEAD", "OPTIONS"}:
        return True
    if method != "POST":
        return False
    path = request.url.path
    if scope.work_write and any(re.fullmatch(p, path) for p in _WORK_WRITE_ROUTES):
        return True
    if scope.page_path_prefixes and any(re.fullmatch(p, path) for p in _PAGE_WRITE_ROUTES):
        return True
    return False


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def require_authenticated(
    authorization: str | None = Header(default=None, include_in_schema=False),
    _credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> Principal:
    """Authenticate any valid token without applying a write-scope decision.

    For the one route every credential may call on itself: revoking its own token.
    """
    return authenticate(authorization)


def require_contributor(
    request: Request,
    authorization: str | None = Header(default=None, include_in_schema=False),
    _credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> Principal:
    # Parse the raw header ourselves to preserve DocPlane's precise error codes;
    # the Security dependency exists to publish the bearer contract in OpenAPI.
    principal = authenticate(authorization)
    if principal.read_only and request.method.upper() not in _SAFE_METHODS:
        # Deny by default. Every POST/PUT/PATCH/DELETE route in DocPlane records
        # state (validation and analysis receipts included), so none is a "read".
        raise HTTPException(status_code=403, detail={"code": "PRINCIPAL_READ_ONLY"})
    if principal.authorization_mode == 'WORK_COLLABORATOR':
        raise HTTPException(status_code=403, detail={'code': 'PRINCIPAL_WRITE_SCOPE_DENIED'})
    if principal.artifact_scopes is not None and not _scoped_write_route_allowed(request):
        raise HTTPException(
            status_code=403,
            detail={"code": "PRINCIPAL_WRITE_SCOPE_DENIED"},
        )
    if principal.authorization_mode == "SCOPED_CONTRIBUTOR" and not scoped_contributor_route_allowed(
        request, principal.write_scope or NO_WRITE_SCOPE
    ):
        raise HTTPException(status_code=403, detail={"code": "PRINCIPAL_WRITE_SCOPE_DENIED"})
    return principal


BOOTSTRAP_HEADER = "X-DocPlane-Bootstrap-Token"

# One shared OpenAPI security scheme for every operator-bootstrap operation. auto_error is
# off so this module keeps the responses callers already receive (HTTP 403, a coded body)
# instead of the generic 403 the framework would produce.
bootstrap_scheme = APIKeyHeader(
    name=BOOTSTRAP_HEADER,
    scheme_name="DocPlaneBootstrapToken",
    description="Operator bootstrap token (DOCPLANE_BOOTSTRAP_TOKEN). Not a contributor bearer credential.",
    auto_error=False,
)


def require_bootstrap_token(value: str | None) -> None:
    configured = os.environ.get("DOCPLANE_BOOTSTRAP_TOKEN", "")
    if not configured:
        raise HTTPException(
            status_code=503,
            detail={"code": "BOOTSTRAP_DISABLED", "message": "bootstrap administration is disabled"},
        )
    if not value:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "BOOTSTRAP_TOKEN_REQUIRED",
                "message": f"the {BOOTSTRAP_HEADER} header is required",
                "remedy": f"Send the operator bootstrap token in the {BOOTSTRAP_HEADER} header.",
            },
        )
    if not hmac.compare_digest(value, configured):
        raise HTTPException(
            status_code=403,
            detail={"code": "BOOTSTRAP_TOKEN_INVALID", "message": "bootstrap token is invalid"},
        )


def require_bootstrap(value: str | None = Security(bootstrap_scheme)) -> None:
    """FastAPI dependency shared by every bootstrap operation."""
    require_bootstrap_token(value)