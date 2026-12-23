"""HTTP-first agent discovery and read contract for DocPlane.

This module owns the unauthenticated cold-start document and the two read
endpoints whose original response semantics were ambiguous. Credential issuance
is implemented separately so it cannot become a second content-write authority.
"""
from __future__ import annotations

import base64
import json
import os
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from app.access_policy import current_access_policy
from app.agent_api import _page_dict, _page_select
from app.agent_auth import Principal, require_contributor
from app.db import get_conn
from app.publication import operation_types

router = APIRouter(tags=["docplane-contract"])

REPLACED_AGENT_PATHS = {
    "/.well-known/docplane.json",
    "/api/v1/pages",
    "/api/v1/search",
}

DISCOVERY_URL = "/.well-known/docplane.json"
DISCOVERY_CONTRACT_VERSION = "docplane-agent-discovery-v4"

ERROR_CATALOG: dict[str, dict[str, str]] = {
    "AUTH_REQUIRED": {
        "message": "An individual DocPlane contributor bearer token is required.",
        "remedy": "Follow authentication.token_acquisition in /.well-known/docplane.json, then send Authorization: Bearer <token>.",
    },
    "AUTH_SCHEME_INVALID": {
        "message": "The Authorization header is not a valid bearer credential.",
        "remedy": "Send exactly Authorization: Bearer <token>.",
    },
    "AUTH_TOKEN_INVALID": {
        "message": "The bearer token is unknown or malformed.",
        "remedy": "Check that the complete issued token was supplied, or acquire a replacement using the discovery contract.",
    },
    "AUTH_PRINCIPAL_INACTIVE": {
        "message": "The principal or token has been revoked or disabled.",
        "remedy": "Stop retrying this credential and acquire the correct named principal token.",
    },
    "AUTH_TOKEN_EXPIRED": {
        "message": "The bearer token has expired.",
        "remedy": "Acquire a new time-bounded token using the discovery contract.",
    },
    "BOOTSTRAP_TOKEN_REQUIRED": {
        "message": "The operator bootstrap token header was not sent. Bootstrap operations use X-DocPlane-Bootstrap-Token, not a bearer credential.",
        "remedy": "Operators send the bootstrap token in the X-DocPlane-Bootstrap-Token header (OpenAPI security scheme DocPlaneBootstrapToken). Contributors cannot use these operations.",
    },
    "BOOTSTRAP_TOKEN_INVALID": {
        "message": "The operator bootstrap token was sent but is not valid.",
        "remedy": "Check the operator bootstrap token. Do not retry in a loop.",
    },
    "BOOTSTRAP_DISABLED": {
        "message": "Bootstrap administration is not configured on this deployment (HTTP 503).",
        "remedy": "An operator must configure the bootstrap token before these operations can be used.",
    },
    "SELF_ISSUE_DISABLED": {
        "message": "Self-service credential issuance is disabled for this deployment.",
        "remedy": "Follow the managed token-acquisition procedure in the discovery contract.",
    },
    "SELF_ISSUE_RATE_LIMITED": {
        "message": "The private-fabric credential issuance ceiling was reached.",
        "remedy": "Reuse an existing unexpired token or wait for the Retry-After interval returned with the response.",
    },
    "IDEMPOTENCY_KEY_REQUIRED": {
        "message": "This mutation requires an Idempotency-Key header.",
        "remedy": "Retry with a stable unique key and reuse it only for an identical request.",
    },
    "IDEMPOTENCY_KEY_REUSED": {
        "message": "The supplied Idempotency-Key already identifies different request data.",
        "remedy": "Replay the original request exactly or choose a new key for the new intent.",
    },
    "PAGE_NOT_FOUND": {
        "message": "The requested page does not exist.",
        "remedy": "Use /api/v1/resolve or /api/v1/search to resolve the current resource_id and path.",
    },
    "PAGE_VERSION_NOT_FOUND": {
        "message": "The requested historical page revision does not exist.",
        "remedy": "Read /api/v1/pages/{resource_id}/history and choose a listed revision.",
    },
    "PAGE_REVISION_STALE": {
        "message": "The page changed after this edit was prepared.",
        "remedy": "Read the current page, rebase the intended edit on the returned current revision, and submit again with a new Idempotency-Key.",
    },
    "PAGE_SECTION_NOT_FOUND": {
        "message": "The requested heading is not present in the current page revision.",
        "remedy": "Read the current outline view and retry with one of its heading_id values.",
    },
    "PATCH_OCCURRENCE_MISMATCH": {
        "message": "A patch anchor did not occur exactly as many times as expected.",
        "remedy": "Read the current section or page, choose a unique exact old_text anchor, and retry with the current revision and a new Idempotency-Key.",
    },
    "PATCH_EDIT_INVALID": {
        "message": "A patch edit does not satisfy the exact-edit contract.",
        "remedy": "Supply old_text, new_text and optionally expected_occurrences; old_text must be non-empty and old_text/new_text must differ.",
    },
    "PATCH_OLD_TEXT_EMPTY": {
        "message": "An exact patch anchor cannot be empty.",
        "remedy": "Choose a non-empty, preferably unique old_text anchor from the current page revision.",
    },
    "PATCH_EDITS_OVERLAP": {
        "message": "Two requested exact-text edits overlap in the original page.",
        "remedy": "Combine the overlapping edits into one exact replacement and retry with a new Idempotency-Key.",
    },
    "PATCH_NO_CHANGE": {
        "message": "The requested patch would not change the page.",
        "remedy": "Re-read the current revision and submit only an edit that changes content.",
    },
    "CHANGE_NOT_FOUND": {
        "message": "The requested change does not exist.",
        "remedy": "List recent changes or create a new change for the intended work.",
    },
    "CHANGE_NOT_MUTABLE": {
        "message": "The change is no longer mutable in its current state.",
        "remedy": "Create a new corrective change; published changes remain immutable audit records.",
    },
    "CHANGE_VALIDATION_FAILED": {
        "message": "The candidate change failed validation and was not published.",
        "remedy": "Inspect validation.errors and each operation receipt, correct the request, then validate again.",
    },
    "WORKSPACE_NOT_FOUND": {
        "message": "The requested workspace classification does not exist.",
        "remedy": "Use an existing workspace_key returned by a page or the corpus structure endpoints.",
    },
    "RESOLVE_INPUT_REQUIRED": {
        "message": "Page resolution requires either path or title.",
        "remedy": "Retry /api/v1/resolve with exactly one useful path or title value.",
    },
}

REQUIRED_IDEMPOTENCY_PATHS = {
    "/api/v1/pages/{resource_id}/rollback",
    "/api/v1/pages/{resource_id}/replace",
    "/api/v1/pages/{resource_id}/patch",
    "/api/v1/changes",
    "/api/v1/changes/{change_id}/operations",
    "/api/v1/changes/{change_id}/publish",
    "/api/v1/changes/{change_id}/comments",
    "/api/v1/changes/{change_id}/abandon",
    "/api/v1/publication/retry",
}


def remove_replaced_routes(agent_router: Any) -> None:
    """Remove the superseded monolithic routes before assembling the ASGI app."""
    agent_router.routes[:] = [
        route
        for route in agent_router.routes
        if getattr(route, "path", None) not in REPLACED_AGENT_PATHS
    ]


def enrich_error_detail(detail: Any) -> Any:
    if not isinstance(detail, dict):
        return detail
    code = detail.get("code")
    if not isinstance(code, str) or code not in ERROR_CATALOG:
        return detail
    return {
        "code": code,
        **ERROR_CATALOG[code],
        "docs_url": DISCOVERY_URL,
        **detail,
    }


async def enriched_http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": jsonable_encoder(enrich_error_detail(exc.detail))},
        headers=exc.headers,
    )


def install_agent_contract(app: Any) -> None:
    """Install error enrichment and accurate required-header OpenAPI metadata."""
    app.add_exception_handler(HTTPException, enriched_http_exception_handler)

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        for path in REQUIRED_IDEMPOTENCY_PATHS:
            operation = schema.get("paths", {}).get(path, {}).get("post")
            if operation is None:
                continue
            for parameter in operation.get("parameters", []):
                if parameter.get("in") == "header" and parameter.get("name") == "Idempotency-Key":
                    parameter["required"] = True
                    break
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi


def _error_catalog_document() -> dict[str, dict[str, str]]:
    return {
        code: {**entry, "docs_url": DISCOVERY_URL}
        for code, entry in sorted(ERROR_CATALOG.items())
    }


def _token_acquisition_document() -> dict[str, Any]:
    policy = current_access_policy()
    if policy.self_service:
        return {
            "access_profile": policy.profile,
            "mode": "self-service",
            "self_service": True,
            "requires_existing_credential": False,
            "endpoint": "/api/v1/auth/self-issue",
            "method": "POST",
            "request": {
                "display_name": "claude-code@host",
                "client_context": "optional audit label",
                "read_only": "optional boolean; true issues a READ_ONLY token that cannot mutate any state",
            },
            "unknown_request_fields": "rejected with 422",
            "principal_kind": "AGENT",
            "role": "CONTRIBUTOR",
            "read_only_role": "READ_ONLY (opt in with read_only: true; reads only, never mutates)",
            "self_revoke": {"endpoint": "/api/v1/auth/self-revoke", "method": "POST", "effect": "revokes only the presented token"},
            "default_ttl_seconds": policy.self_issue_ttl_seconds,
            "maximum_ttl_seconds": 86400,
            "credentials_returned_by_discovery": False,
            "rate_limit": {
                "scope": "observed routed source fingerprint",
                "burst": {
                    "limit": policy.source_burst_limit,
                    "window_seconds": policy.source_burst_window_seconds,
                },
                "sustained": {
                    "limit": policy.source_limit_per_hour,
                    "window_seconds": 3600,
                },
                "global_sustained": {
                    "limit": policy.global_limit_per_hour,
                    "window_seconds": 3600,
                },
                "rejection": {
                    "status": 429,
                    "retry_header": "Retry-After",
                    "error_code": "SELF_ISSUE_RATE_LIMITED",
                },
            },
            "procedure": "POST the documented JSON body to the endpoint. The clear bearer token is returned once; no bootstrap secret or human approval is required.",
        }
    return {
        "access_profile": policy.profile,
        "mode": "operator-issued",
        "self_service": False,
        "requires_existing_credential": True,
        "endpoint": None,
        "credentials_returned_by_discovery": False,
        "request": ["display_name", "principal_kind", "requested_expiry"],
        "procedure": "Ask a DocPlane operator to issue a named contributor token. The bootstrap credential remains operator-only and is never exposed over discovery.",
        "bootstrap_authentication": "Operator bootstrap operations declare the OpenAPI security scheme DocPlaneBootstrapToken (header X-DocPlane-Bootstrap-Token). A missing header returns 403 BOOTSTRAP_TOKEN_REQUIRED, an invalid one 403 BOOTSTRAP_TOKEN_INVALID.",
        "operator_helper": "scripts/bootstrap-contributor.sh",
        "agent_default_expiry": "24h when the helper is used without an explicit expiry",
    }


@router.get("/.well-known/docplane.json")
def discovery() -> dict[str, Any]:
    operations = operation_types()
    site_name = os.environ.get("DOCPLANE_SITE_NAME", "DocPlane").strip() or "DocPlane"
    acquisition = _token_acquisition_document()
    return {
        "product": "DocPlane",
        "site_name": site_name,
        "contract_version": DISCOVERY_CONTRACT_VERSION,
        "entrypoint": DISCOVERY_URL,
        "openapi": "/openapi.json",
        "health": "/healthz",
        "authority": {
            "content": "PostgreSQL",
            "publication": "direct revision-bound publication",
            "review_required": False,
            "rendered_docs_are_derived": True,
        },
        "authentication": {
            "scheme": "Bearer",
            "header": "Authorization: Bearer <token>",
            "principal_model": "one named token per human, agent or automation principal",
            "token_acquisition": acquisition,
        },
        "required_headers": {
            "authenticated_requests": ["Authorization"],
            "mutations": ["Authorization", "Idempotency-Key"],
            "idempotency_rule": "Reuse a key only for an exactly identical request; use a new key for changed intent.",
        },
        "quick_start": {
            "discover": [
                "HEAD / and follow the Link rel=describedby header, or GET /.well-known/docplane.json",
                "GET /openapi.json",
            ],
            "authenticate": (
                ["POST /api/v1/auth/self-issue", "Use the returned token as Authorization: Bearer <token>."]
                if acquisition["self_service"]
                else ["Follow authentication.token_acquisition.procedure."]
            ),
            "read": [
                "GET /api/v1/search?q=<term>",
                "GET /api/v1/resolve?path=<markdown-path>",
                "GET /api/v1/pages/{resource_id}?view=edit_context",
            ],
            "single_page_replace": [
                "Read the page and retain resource_id plus revision.",
                "POST /api/v1/pages/{resource_id}/replace with expected_revision, content and purpose.",
                "Treat HTTP 409 PAGE_REVISION_STALE as a required rebase, never as success.",
                "Publication rebuilds the served corpus before responding: allow at least "
                "publication.client_timeout_seconds_min for the request.",
                "If the request times out, the write may still have committed. Re-read the page, "
                "or replay the identical Idempotency-Key. Never retry with a new key.",
                "Confirm the result from page.revision and page.version in the response rather "
                "than assuming success.",
            ],
            "targeted_edit": [
                "Prefer a bounded operation over replacing a whole document for a small edit.",
                "REPLACE_SECTION, INSERT_AFTER_HEADING and INSERT_BEFORE_HEADING send only the "
                "affected region instead of the entire page.",
                "Use them through the multi_operation_change flow; see operation_contracts for "
                "the exact payload schema of each operation type.",
            ],
            "multi_operation_change": [
                "POST /api/v1/changes",
                "POST /api/v1/changes/{change_id}/operations for each bounded operation",
                "POST /api/v1/changes/{change_id}/validate",
                "POST /api/v1/changes/{change_id}/publish",
            ],
            "cleanup": "POST /api/v1/changes/{change_id}/abandon closes an unpublished probe or discarded change.",
        },
        "operation_types": operations,
        "surfaces": {
            "self_issue": "/api/v1/auth/self-issue" if acquisition["self_service"] else None,
            "pages": "/api/v1/pages",
            "redirects": "/api/v1/redirects",
            "search": "/api/v1/search",
            "resolve": "/api/v1/resolve",
            "changes": "/api/v1/changes",
            "single_page_replace": "/api/v1/pages/{resource_id}/replace",
            "reorganisation": "/api/v1/reorganisation/plans",
            "events": "/api/v1/events",
            "work": "/api/v1/initiatives",
            "certification": "/api/v1/certification/status",
        },
        "publication": {
            "model": "synchronous",
            "note": (
                "A successful mutation rebuilds and seals the served corpus before it responds. "
                "Response time therefore scales with corpus size, not with the size of the edit."
            ),
            "client_timeout_seconds_min": 120,
            "retry_rule": (
                "A timed-out mutation may still have committed. Re-read the page or replay the "
                "identical Idempotency-Key; never retry with a new key."
            ),
        },
        "result_counts": {
            "count": "number of records returned in this response",
            "total": "total records matching the filters before limit",
            "truncated": "true when more records follow this page; pass next_cursor with the same filters to continue",
            "next_cursor": "opaque keyset cursor, null on the last page (GET /api/v1/pages and /api/v1/redirects)",
        },
        "errors": _error_catalog_document(),
        "legacy": {
            "legacy_docs_api_contract_applies": False,
            "instruction": "Do not use legacy Docs API endpoint names. Start only from this discovery document or /openapi.json.",
        },
    }


def _page_filters(status: str, path: str | None, workspace_key: str | None) -> tuple[str, list[Any]]:
    predicates: list[str] = []
    params: list[Any] = []
    if status != "all":
        predicates.append("p.status = %s")
        params.append(status)
    if path:
        predicates.append("p.path = %s")
        params.append(path)
    if workspace_key:
        predicates.append("w.workspace_key = %s")
        params.append(workspace_key)
    where = " WHERE " + " AND ".join(predicates) if predicates else ""
    return where, params


PAGINATION = "keyset-v1"


def _encode_cursor(kind: str, filters: dict[str, Any], after: str) -> str:
    payload = {"v": 1, "kind": kind, "filters": filters, "after": after}
    return base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).decode("ascii")


def _decode_cursor(cursor: str | None, kind: str, filters: dict[str, Any]) -> str | None:
    """Return the keyset position, or None when no cursor was sent.

    The cursor carries the filters it was issued under. A continuation must repeat them
    unchanged; a different filter would otherwise silently splice two result sets.
    """
    if not isinstance(cursor, str):
        # None, or the unresolved Query() default when the handler is called directly
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        if (not isinstance(payload, dict) or payload.get("v") != 1 or payload.get("kind") != kind
                or not isinstance(payload.get("after"), str) or not isinstance(payload.get("filters"), dict)):
            raise ValueError
    except Exception:
        raise HTTPException(status_code=422, detail={
            "code": "PAGINATION_CURSOR_INVALID",
            "message": "cursor is not a cursor issued by this endpoint",
            "remedy": "Restart the listing without a cursor.",
        }) from None
    if payload["filters"] != filters:
        raise HTTPException(status_code=422, detail={
            "code": "PAGINATION_CURSOR_FILTER_MISMATCH",
            "message": "the filters differ from the ones the cursor was issued under",
            "remedy": "Repeat the original filters unchanged with next_cursor, or restart without a cursor.",
        })
    return payload["after"]


@router.get("/api/v1/pages")
def list_pages(
    status: str = Query(default="active", pattern="^(active|archived|all)$"),
    path: str | None = Query(default=None),
    workspace_key: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
    cursor: str | None = Query(default=None, max_length=2048, description="next_cursor from the previous page; repeat the same filters"),
    principal: Principal = Depends(require_contributor),
) -> dict[str, Any]:
    del principal
    filters = {"status": status, "path": path, "workspace_key": workspace_key}
    after = _decode_cursor(cursor, "pages", filters)
    where, filter_params = _page_filters(status, path, workspace_key)
    page_where, page_params = where, list(filter_params)
    if after is not None:
        page_where += (" AND " if page_where else " WHERE ") + "p.path > %s"
        page_params.append(after)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT count(*) FROM docs.pages p JOIN docplane.workspaces w ON w.workspace_id = p.workspace_id" + where,
            filter_params,
        )
        total = int(cur.fetchone()[0])
        cur.execute(
            _page_select() + page_where + " ORDER BY p.path LIMIT %s",
            [*page_params, limit + 1],
        )
        rows = cur.fetchall()
    truncated = len(rows) > limit
    pages = [_page_dict(row) for row in rows[:limit]]
    next_cursor = _encode_cursor("pages", filters, pages[-1]["path"]) if truncated else None
    return {"pages": pages, "count": len(pages), "total": total, "limit": limit,
            "truncated": truncated, "next_cursor": next_cursor, "pagination": PAGINATION}


# The docs.redirects path contract (CHECK constraint and the ADD/REMOVE_REDIRECT payload schema).
REDIRECT_PATH_PATTERN = r"^[a-z0-9/_-]+\.md$"


@router.get("/api/v1/redirects")
def list_redirects(
    to_path: str | None = Query(default=None, pattern=REDIRECT_PATH_PATTERN),
    limit: int = Query(default=500, ge=1, le=2000),
    cursor: str | None = Query(default=None, max_length=2048, description="next_cursor from the previous page; repeat the same filters"),
    principal: Principal = Depends(require_contributor),
) -> dict[str, Any]:
    """Read-only view of the authored redirects (docs.redirects), one row per source path.

    Tooling that must know which redirects exist, or which ones target a page before it is
    archived or moved, reads them here instead of from the database. Mutation stays with
    the ADD_REDIRECT / REMOVE_REDIRECT change operations. `to_path` filters to the redirects
    whose immediate target is that page; chains are not followed. `total` is the full match
    count, so a caller can tell a truncated page from a complete one."""
    del principal
    filters = {"to_path": to_path}
    after = _decode_cursor(cursor, "redirects", filters)
    where, params = ("", [])
    if to_path is not None:
        where, params = " WHERE to_path = %s", [to_path]
    page_where, page_params = where, list(params)
    if after is not None:
        page_where += (" AND " if page_where else " WHERE ") + "from_path > %s"
        page_params.append(after)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM docs.redirects" + where, params)
        total = int(cur.fetchone()[0])
        cur.execute(
            "SELECT from_path, to_path, revision, version, updated_at FROM docs.redirects"
            + page_where + " ORDER BY from_path LIMIT %s",
            [*page_params, limit + 1],
        )
        rows = cur.fetchall()
    truncated = len(rows) > limit
    redirects = [
        {"from_path": r[0], "to_path": r[1], "revision": r[2], "version": int(r[3]),
         "updated_at": r[4].isoformat() if r[4] is not None else None}
        for r in rows[:limit]
    ]
    next_cursor = _encode_cursor("redirects", filters, redirects[-1]["from_path"]) if truncated else None
    return {"redirects": redirects, "count": len(redirects), "total": total, "limit": limit,
            "truncated": truncated, "next_cursor": next_cursor, "pagination": PAGINATION}


def search_snippet(content: str, query: str, radius: int = 180) -> str:
    text = re.sub(r"\s+", " ", str(content)).strip()
    if not text:
        return ""
    matched_query = query
    index = text.casefold().find(query.casefold())
    if index < 0:
        for term in _search_terms(query):
            index = text.casefold().find(term)
            if index >= 0:
                matched_query = term
                break
    if index < 0:
        return text[: radius * 2] + ("…" if len(text) > radius * 2 else "")
    start = max(0, index - radius)
    end = min(len(text), index + len(matched_query) + radius)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _matched_in(page: dict[str, Any], query: str) -> list[str]:
    terms = _search_terms(query)
    fields = {
        "title": page.get("title"),
        "path": page.get("path"),
        "nav_path": page.get("nav_path"),
        "content": page.get("content"),
    }
    return [
        name
        for name, value in fields.items()
        if any(term in str(value or "").casefold() for term in terms)
    ]


_SEARCH_FIELDS = ("p.title", "p.path", "p.nav_path", "p.content")
_MAX_SEARCH_TERMS = 12


def _search_terms(query: str) -> list[str]:
    """Return stable, bounded technical search terms in caller order."""
    terms = re.findall(r"\w+(?:[-.]\w+)*", query.casefold())
    unique_terms = list(dict.fromkeys(terms))
    return unique_terms[:_MAX_SEARCH_TERMS] or [query.casefold().strip()]


def _term_predicate(terms: list[str]) -> tuple[str, list[str]]:
    field_predicate = "(" + " OR ".join(f"{field} ILIKE %s" for field in _SEARCH_FIELDS) + ")"
    predicates = [field_predicate for _term in terms]
    params = [f"%{term}%" for term in terms for _field in _SEARCH_FIELDS]
    return " AND ".join(predicates), params


def _term_rank(terms: list[str]) -> tuple[str, list[str]]:
    weights = {"p.title": 8, "p.path": 4, "p.nav_path": 2, "p.content": 1}
    clauses: list[str] = []
    params: list[str] = []
    for term in terms:
        for field in _SEARCH_FIELDS:
            clauses.append(f"CASE WHEN {field} ILIKE %s THEN {weights[field]} ELSE 0 END")
            params.append(f"%{term}%")
    return " + ".join(clauses), params


@router.get("/api/v1/search")
def search_pages(
    q: str = Query(min_length=2, max_length=500),
    include_archived: bool = False,
    limit: int = Query(default=20, ge=1, le=100),
    principal: Principal = Depends(require_contributor),
) -> dict[str, Any]:
    del principal
    terms = _search_terms(q)
    term_predicate, filter_params = _term_predicate(terms)
    term_rank, rank_params = _term_rank(terms)
    phrase_pattern = f"%{q}%"
    active_clause = "" if include_archived else " AND p.status = 'active'"
    predicate = " WHERE " + term_predicate + active_clause
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT count(*) FROM docs.pages p JOIN docplane.workspaces w ON w.workspace_id = p.workspace_id" + predicate,
            filter_params,
        )
        total = int(cur.fetchone()[0])
        cur.execute(
            _page_select()
            + predicate
            + " ORDER BY CASE WHEN p.title ILIKE %s THEN 0 WHEN p.path ILIKE %s THEN 1 "
            + "WHEN p.nav_path ILIKE %s THEN 2 WHEN p.content ILIKE %s THEN 3 ELSE 4 END, "
            + "(" + term_rank + ") DESC, p.path LIMIT %s",
            [*filter_params, *([phrase_pattern] * 4), *rank_params, limit],
        )
        rows = cur.fetchall()
    results = []
    for row in rows:
        page = _page_dict(row, include_content=True)
        results.append(
            {
                "resource_id": page["resource_id"],
                "path": page["path"],
                "title": page["title"],
                "nav_path": page["nav_path"],
                "revision": page["revision"],
                "version": page["version"],
                "workspace_key": page["workspace_key"],
                "summary": page["summary"],
                # AUTHORED vs GENERATED is the field that says "do not edit me".
                # _page_select already retrieves it and _page_dict already maps
                # it, so surfacing it here costs nothing — it was simply dropped
                # when this result dict was assembled. Without it, a client that
                # discovers a page through search has no way to know it is
                # derived output short of a second request per result.
                "provenance": page["provenance"],
                "snippet": search_snippet(page["content"], q),
                "matched_in": _matched_in(page, q),
                "uri": page["uri"],
            }
        )
    return {
        "query": q,
        "terms": terms,
        "results": results,
        "count": len(results),
        "total": total,
        "limit": limit,
    }
