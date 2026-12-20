"""Page-path enforcement for SCOPED_CONTRIBUTOR principals.

The route allowlist in ``agent_auth.require_contributor`` decides which write
routes such a principal may call. This module decides *which pages* it may
touch: every operation must be one of the content-editing types, target a page
whose path lies under one of the principal's prefixes, and belong to a change
the principal authored. The checks run when an operation is added and again,
over the whole change, at validate and publish, so no route can publish an
operation that escaped the first check.
"""
from __future__ import annotations

from typing import Any, Iterable

from fastapi import HTTPException

from app.agent_auth import NO_WRITE_SCOPE, Principal

SCOPED_PAGE_OPERATION_TYPES = frozenset({
    "CREATE_PAGE",
    "REPLACE_DOCUMENT",
    "PATCH_TEXT",
    "REPLACE_SECTION",
    "INSERT_BEFORE_HEADING",
    "INSERT_AFTER_HEADING",
})


def _deny(code: str) -> HTTPException:
    return HTTPException(status_code=403, detail={"code": code})


def is_scoped_contributor(principal: Principal) -> bool:
    return principal.authorization_mode == "SCOPED_CONTRIBUTOR"


def path_in_scope(path: str | None, prefixes: Iterable[str]) -> bool:
    if not path or path.startswith("/") or "\\" in path:
        return False
    if any(part in {"", ".", ".."} for part in path.split("/")):
        return False
    return any(path.startswith(prefix) for prefix in prefixes)


def _page_path(conn, resource_id: str) -> str | None:
    cur = conn.cursor()
    cur.execute("SELECT path FROM docs.pages WHERE resource_id = %s", (resource_id,))
    row = cur.fetchone()
    return row[0] if row else None


def require_change_author(conn, principal: Principal, change_id: str) -> None:
    if not is_scoped_contributor(principal):
        return
    cur = conn.cursor()
    cur.execute(
        "SELECT author_principal_id::text FROM docs.changes WHERE change_id = %s",
        (change_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "CHANGE_NOT_FOUND"})
    if row[0] != principal.principal_id:
        raise _deny("PRINCIPAL_CHANGE_SCOPE_DENIED")


def require_scoped_operation(
    conn, principal: Principal, operation_type: str,
    page_resource_id: str | None, payload: dict[str, Any] | None,
) -> None:
    if not is_scoped_contributor(principal):
        return
    scope = principal.write_scope or NO_WRITE_SCOPE
    if operation_type not in SCOPED_PAGE_OPERATION_TYPES:
        raise _deny("PRINCIPAL_CHANGE_OPERATION_DENIED")
    payload = payload or {}
    if page_resource_id is not None:
        path = _page_path(conn, page_resource_id)
        if "path" in payload and payload["path"] != path:
            raise _deny("PRINCIPAL_PAGE_PATH_SCOPE_DENIED")
    else:
        path = payload.get("path")
    if not path_in_scope(path, scope.page_path_prefixes):
        raise _deny("PRINCIPAL_PAGE_PATH_SCOPE_DENIED")


def require_scoped_change(
    conn, principal: Principal, change_id: str,
    operations: list[dict[str, Any]] | None = None,
) -> None:
    """Re-check a whole change: author, operation types and every target path."""
    if not is_scoped_contributor(principal):
        return
    require_change_author(conn, principal, change_id)
    if operations is None:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT operation_type, page_resource_id::text, payload
              FROM docs.change_operations WHERE change_id = %s
            """,
            (change_id,),
        )
        operations = [
            {"operation_type": r[0], "page_resource_id": r[1], "payload": r[2]}
            for r in cur.fetchall()
        ]
    for op in operations:
        require_scoped_operation(
            conn, principal, op["operation_type"], op.get("page_resource_id"),
            op.get("payload") if isinstance(op.get("payload"), dict) else {},
        )


def require_scoped_page_path(principal: Principal, path: str | None) -> None:
    """For the one-call page shortcuts: refuse before any change is created."""
    if not is_scoped_contributor(principal):
        return
    scope = principal.write_scope or NO_WRITE_SCOPE
    if not path_in_scope(path, scope.page_path_prefixes):
        raise _deny("PRINCIPAL_PAGE_PATH_SCOPE_DENIED")
