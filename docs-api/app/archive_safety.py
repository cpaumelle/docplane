"""Archival safety evidence for direct publication (#112).

Archiving a page changes only its status; it deletes nothing. What it can break is every
ACTIVE page that still links to it, because the archived page stops being served (404
unless an explicit valid successor redirect exists). This module answers one question
about a *candidate* corpus, after every operation of a change has been applied:

    which active pages newly point at a page this change archives?

It reuses ``migration.links.scan_stale_references`` (the same link parser, protected
contexts and evidence-surface rule the move/rewrite machinery uses) and adds no parser.
It is pure: no database, no I/O, no content mutation.

Scope is deliberately narrow:

- Only pages that go active -> archived in THIS change are examined. Historical debt
  (links to pages archived earlier) never blocks an unrelated publication.
- References are judged on the FINAL candidate content, so repairing a link in the same
  publication that archives its target passes, and a source archived in the same
  publication is not a source at all.
- A reference in protected evidence (code fences, inline code, blockquotes, evidence
  surfaces) is reported separately and never blocks.
- An archived path with an explicit redirect to an active page still resolves; the
  reference is reported as covered, not broken.
"""
from __future__ import annotations

from typing import Any

from migration.links import scan_stale_references

CONTRACT_VERSION = "archive-impact-v1"


def _entry(page: dict[str, Any], status_before: str | None, status_after: str) -> dict[str, Any]:
    return {
        "resource_id": str(page["resource_id"]),
        "path": page["path"],
        "status_before": status_before,
        "status_after": status_after,
    }


def archive_impact(original_pages: list[dict[str, Any]], candidate_pages: list[dict[str, Any]],
                   redirects: dict[str, str]) -> dict[str, Any]:
    """Status transitions and active-reference impact of a candidate corpus."""
    before = {str(page["resource_id"]): page for page in original_pages}
    archived: list[dict[str, Any]] = []
    restored: list[dict[str, Any]] = []
    for page in sorted(candidate_pages, key=lambda item: item["path"]):
        previous = before.get(str(page["resource_id"]))
        if previous is None:
            continue
        if previous["status"] == "active" and page["status"] == "archived":
            archived.append(_entry(page, previous["status"], page["status"]))
        elif previous["status"] == "archived" and page["status"] == "active":
            restored.append(_entry(page, previous["status"], page["status"]))

    active = {page["path"]: page for page in candidate_pages if page["status"] == "active"}
    broken: list[dict[str, Any]] = []
    covered: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []
    if archived:
        targets = {item["path"]: item for item in archived}
        unintended, preserved = scan_stale_references({path: page["content"] for path, page in active.items()}, targets)

        def row(page_path: str, line: int, target: str, resolved: str) -> dict[str, Any]:
            source = active[page_path]
            return {
                "source_resource_id": str(source["resource_id"]),
                "source_path": page_path,
                "line": line,
                "link_target": target,
                "archived_resource_id": targets[resolved]["resource_id"],
                "archived_path": resolved,
            }

        for ref in unintended:
            resolved = next(c for c in ref.resolved_candidates if c in targets)
            item = row(ref.page, ref.line, ref.target, resolved)
            successor = redirects.get(resolved)
            if successor is not None and successor in active:
                covered.append({**item, "redirect_to": successor})
            else:
                broken.append(item)
        for kept in preserved:
            protected.append({**row(kept.page, kept.line, kept.target, kept.resolved), "reason": kept.reason.value})
    key = lambda item: (item["source_path"], item["line"], item["archived_path"])  # noqa: E731
    return {
        "contract_version": CONTRACT_VERSION,
        "archived": archived,
        "restored": restored,
        "broken_references": sorted(broken, key=key),
        "redirect_covered_references": sorted(covered, key=key),
        "protected_references": sorted(protected, key=key),
    }


def archive_errors(impact: dict[str, Any]) -> list[dict[str, Any]]:
    """One actionable error per archived page that would leave active pages with dead links."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in impact["broken_references"]:
        grouped.setdefault(item["archived_resource_id"], []).append(item)
    errors = []
    for resource_id, items in sorted(grouped.items(), key=lambda pair: pair[1][0]["archived_path"]):
        errors.append({
            "code": "ARCHIVE_BREAKS_ACTIVE_REFERENCES",
            "archived_resource_id": resource_id,
            "archived_path": items[0]["archived_path"],
            "references": [{key: value for key, value in item.items()
                            if key not in ("archived_resource_id", "archived_path")} for item in items],
            "remedy": (
                "Active pages would be left linking to a page that stops being served. In the same "
                "change: repair or remove each listed link, archive the source page too, or add an "
                "explicit redirect from the archived path to an active successor. Otherwise do not "
                "archive this page."
            ),
        })
    return errors
