"""Structural corpus review helpers.

This module reports counts and naming patterns without inferring document
quality or authorising mutation from structural signals alone.
"""
from __future__ import annotations

import collections
import hashlib
import posixpath
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from app.maintenance_policy import review_flags

GENERATOR_VERSION = "1.1.0"
VALID_LIFECYCLES = {
    "REFERENCE",
    "OPERATION",
    "ACTIVE",
    "PAUSED",
    "BACKLOG",
    "ARCHIVED",
}
_FIELD_RE = re.compile(r"\*\*Lifecycle:\*\*\s*([A-Za-z_-]+)", re.IGNORECASE)
_COMMENT_RE = re.compile(r"<!--\s*lifecycle:\s*([A-Za-z_-]+)\s*-->", re.IGNORECASE)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_STEM_RE = re.compile(r"^[a-z0-9]+", re.IGNORECASE)
DIRECT_PAGE_THRESHOLD = 10
# Governed archive namespaces: a directory with a path segment named exactly like one of these
# is retained history whose pages are expected to be archived. Defined, with the rest of the
# lifecycle policy, in docs/architecture/KNOWLEDGE_LIFECYCLE_MODEL.md; change that section first.
ARCHIVE_NAMESPACE_SEGMENTS = ("archive",)
POLICY_REFERENCE = "docs/architecture/KNOWLEDGE_LIFECYCLE_MODEL.md"


def lifecycle_of(content: str | None) -> str | None:
    field = _FIELD_RE.search(content or "")
    comment = _COMMENT_RE.search(content or "")
    value = field.group(1) if field else (comment.group(1) if comment else None)
    return value.strip().upper() if value else None


def archive_namespace(directory: str) -> str | None:
    """The governed archive namespace that contains ``directory``, or None."""
    parts = [] if directory == "(root)" else directory.split("/")
    for index, part in enumerate(parts):
        if part in ARCHIVE_NAMESPACE_SEGMENTS:
            return "/".join(parts[: index + 1])
    return None


def corpus_fingerprint(pages: Iterable[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for page in sorted(pages, key=lambda item: str(item.get("path", ""))):
        digest.update(
            f"{page.get('path', '')}\t{page.get('revision', '')}\n".encode("utf-8")
        )
    return digest.hexdigest()[:16]


def _section(path: str) -> str:
    return path.split("/", 1)[0] if "/" in path else "(root)"


def _directory(path: str) -> str:
    return posixpath.dirname(path) or "(root)"


def _depth(path: str) -> int:
    return path.count("/") + 1


# ---------------------------------------------------------------------------
# Internal link integrity.
#
# A link between two corpus pages is a structural fact the corpus already owns:
# resolving one needs the page list, the archived list and the redirect map, all
# of which live in this database. Nothing here interprets meaning — a link either
# lands on a page that exists or it does not.
#
# This is deliberately server-side. Link resolution depends on conventions only
# DocPlane knows: which prefixes are application routes rather than pages, that a
# directory URL is served by its `index.md`, and the contents of `docs.redirects`
# (which has no read API at all). An external checker has to guess all three, and
# guessing produces false positives in both directions.
# ---------------------------------------------------------------------------

# `[^\]]` already matches newline. Do NOT write `(?:[^\]]|\n)*?` — that ambiguous
# alternation backtracks catastrophically on long link-free prose.
_LINK_RE = re.compile(r"(?<!\!)\[[^\]]{0,400}\]\(\s*([^)\s]+)")

# Served by the application, not by the page corpus. A link to /dashboard/ is
# correct and must never be reported as a dangling page reference.
APP_ROUTE_PREFIXES = frozenset({
    "dashboard", "api", "healthz", "openapi.json", ".well-known", "static", "assets",
})

# Retired documentation origins. Content there is a frozen pre-migration snapshot,
# so a link to one is stale by definition even though the host still answers.
RETIRED_DOC_HOSTS = ("docs.charliehub.net", "docs-api.charliehub.net")

# The all-broken catastrophe detector is observatory-scale by construction, and the
# minimum sample is what makes it meaningful rather than universal. On the live corpus
# (~3.7k internal links) a 100%-broken result cannot arise naturally and always means
# the resolver is wrong. On a handful of links it is unremarkable: two genuinely dead
# links on a two-link page are simply two dead links, not evidence of a fault. Below
# this sample size the guard therefore stays off and real findings are reported
# normally.
#
# The condition is deliberately "every internal link", not a high ratio. A partial
# resolver fault — say the redirect map failing to load — moves a bounded slice of
# links into `broken` and is indistinguishable from genuine rot, so widening the
# ratio would trade a precise catastrophe detector for a vague one.
RESOLVER_SUSPECT_MIN_SAMPLE = 50

_ASSET_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf", ".json", ".yml",
    ".yaml", ".sh", ".py", ".sql", ".conf", ".service", ".timer", ".txt", ".csv",
    ".zip", ".tar", ".gz", ".ico", ".css", ".js",
)
_EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "tel:", "ftp://", "data:")


def _strip_md(path: str) -> str:
    return path[:-3] if path.endswith(".md") else path


def follow_redirects(path_md: str, redirects: dict[str, str]) -> str | None:
    """Terminal target of a redirect chain, or None if the chain cycles.

    A cycle resolves nowhere, so it must stay broken rather than loop forever or
    be waved through as if it landed somewhere.
    """
    seen: set[str] = set()
    current = path_md
    while current in redirects:
        if current in seen:
            return None
        seen.add(current)
        current = redirects[current]
    return current


def resolve_link(source_path: str, target: str) -> str | None:
    """Page id a markdown link points at, or None when it is not a page link."""
    cleaned = target.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned:
        return None
    if cleaned.startswith("/"):
        base = cleaned.lstrip("/")
    else:
        base = posixpath.normpath(
            posixpath.join(posixpath.dirname(source_path), cleaned)
        )
    base = base.strip("/")
    # normpath leaves leading `..` when a link escapes the corpus root; the served
    # site clamps to root, so match that rather than inventing a parent.
    while base.startswith("../"):
        base = base[3:]
    if base in ("", ".", ".."):
        base = "index"
    return _strip_md(base)


def analyse_links(
    active: list[dict[str, Any]],
    archived: list[dict[str, Any]],
    redirects: dict[str, str],
) -> dict[str, Any]:
    """Classify every markdown link on every active page.

    Counted, never mutated. Links to archived pages are reported separately from
    broken ones: citing archived doctrine is usually deliberate, so it is an
    advisory rather than a defect.
    """
    active_ids = {_strip_md(page["path"]) for page in active}
    archived_ids = {_strip_md(page["path"]) for page in archived}

    counts: collections.Counter = collections.Counter()
    broken: dict[str, list[dict[str, str]]] = collections.defaultdict(list)
    archived_refs: dict[str, list[dict[str, str]]] = collections.defaultdict(list)
    retired_refs: dict[str, list[str]] = collections.defaultdict(list)

    for page in active:
        source = page["path"]
        source_id = _strip_md(source)
        for match in _LINK_RE.finditer(page.get("content") or ""):
            target = match.group(1)
            counts["total"] += 1
            lowered = target.lower()
            if any(host in lowered for host in RETIRED_DOC_HOSTS):
                retired_refs[source].append(target)
                counts["retired_host"] += 1
                continue
            if lowered.startswith(_EXTERNAL_SCHEMES):
                counts["external"] += 1
                continue
            if target.startswith("#"):
                counts["anchor"] += 1
                continue
            if lowered.split("#")[0].split("?")[0].endswith(_ASSET_SUFFIXES):
                counts["asset"] += 1
                continue
            resolved = resolve_link(source, target)
            if resolved is None or resolved == source_id:
                counts["self"] += 1
                continue
            if resolved.split("/", 1)[0] in APP_ROUTE_PREFIXES:
                counts["app_route"] += 1
                continue
            counts["internal"] += 1
            # A directory URL is served by its index page, so try both forms
            # before calling anything broken.
            forms = (resolved, f"{resolved}/index")
            if any(form in active_ids for form in forms):
                counts["active"] += 1
                continue
            if any(form in archived_ids for form in forms):
                archived_refs[source].append({"link": target, "resolved": resolved})
                counts["archived"] += 1
                continue
            terminal = None
            for form in forms:
                candidate = follow_redirects(f"{form}.md", redirects)
                if candidate is not None and candidate != f"{form}.md":
                    terminal = _strip_md(candidate)
                    break
            if terminal and (terminal in active_ids or terminal in archived_ids):
                counts["redirect"] += 1
                continue
            broken[source].append({"link": target, "resolved": resolved})
            counts["broken"] += 1

    # A 100% broken result on a corpus-sized sample means this resolver is wrong, not
    # that every link in the corpus died. Report the anomaly instead of a confident
    # falsehood — and, in build(), decline to score findings we have just declared
    # untrustworthy.
    resolver_suspect = (
        counts["internal"] >= RESOLVER_SUSPECT_MIN_SAMPLE
        and counts["broken"] == counts["internal"]
    )

    dead_targets = collections.Counter(
        entry["resolved"] for entries in broken.values() for entry in entries
    )
    return {
        "checked_pages": len(active),
        "counts": {
            "total_links": counts["total"],
            "external": counts["external"],
            "anchor_only": counts["anchor"],
            "asset": counts["asset"],
            "self_reference": counts["self"],
            "application_route": counts["app_route"],
            "internal": counts["internal"],
            "resolved_active": counts["active"],
            "resolved_archived": counts["archived"],
            "resolved_via_redirect": counts["redirect"],
            "broken": counts["broken"],
            "retired_host": counts["retired_host"],
        },
        "broken_pages": [
            {"path": path, "links": entries}
            for path, entries in sorted(broken.items())
        ],
        "dead_targets": [
            {"target": target, "references": n}
            for target, n in dead_targets.most_common()
        ],
        "archived_reference_pages": [
            {"path": path, "links": entries}
            for path, entries in sorted(archived_refs.items())
        ],
        "retired_host_pages": [
            {"path": path, "links": sorted(set(links))}
            for path, links in sorted(retired_refs.items())
        ],
        "resolver_suspect": resolver_suspect,
        "scoring_suppressed": resolver_suspect,
        "resolver_suspect_contract": {
            "min_sample": RESOLVER_SUSPECT_MIN_SAMPLE,
            "observed_internal": counts["internal"],
            "observed_broken": counts["broken"],
            "rule": (
                "Set when the corpus presents at least min_sample internal links and "
                "every one of them resolves nowhere. Below min_sample the guard is off, "
                "because a fully-broken handful of links is an ordinary outcome rather "
                "than evidence of a resolver fault."
            ),
        },
        "interpretation": (
            "Deterministic link resolution against the active page list, the archived "
            "page list and docs.redirects. Links to archived pages are advisory, not "
            "defects. resolver_suspect marks a suspected fault in this resolver rather "
            "than corpus damage; while it is set, broken links are still reported here "
            "in full but are NOT scored into review candidates, because findings we "
            "have declared untrustworthy must not drive the review queue."
        ),
    }


def build(
    pages: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    redirects: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a structural review model without interpreting document meaning."""
    normalized = [dict(page) for page in pages if page.get("path")]
    active = sorted(
        (page for page in normalized if page.get("status") == "active"),
        key=lambda page: page["path"],
    )
    archived = sorted(
        (page for page in normalized if page.get("status") == "archived"),
        key=lambda page: page["path"],
    )

    for page in active:
        page["lifecycle"] = lifecycle_of(page.get("content"))

    section_rows: dict[str, dict[str, Any]] = {}
    for page in active:
        name = _section(page["path"])
        row = section_rows.setdefault(
            name,
            {
                "name": name,
                "direct": 0,
                "subtree": 0,
                "subdirectories": set(),
                "max_depth": 0,
                "lifecycle": collections.Counter(),
                "knowledge_class": collections.Counter(),
                "archived": 0,
            },
        )
        row["subtree"] += 1
        row["max_depth"] = max(row["max_depth"], _depth(page["path"]))
        if _depth(page["path"]) <= 2:
            row["direct"] += 1
        elif "/" in page["path"]:
            row["subdirectories"].add(page["path"].split("/")[1])
        row["lifecycle"][page["lifecycle"] or "(missing)"] += 1
        row["knowledge_class"][page.get("knowledge_class") or "(missing)"] += 1

    for page in archived:
        name = _section(page["path"])
        row = section_rows.setdefault(
            name,
            {
                "name": name,
                "direct": 0,
                "subtree": 0,
                "subdirectories": set(),
                "max_depth": 0,
                "lifecycle": collections.Counter(),
                "knowledge_class": collections.Counter(),
                "archived": 0,
            },
        )
        row["archived"] += 1

    sections = []
    for row in section_rows.values():
        subtree = row["subtree"]
        sections.append(
            {
                "name": row["name"],
                "direct_pages": row["direct"],
                "subtree_pages": subtree,
                "concentration": round(row["direct"] / subtree, 4) if subtree else 0.0,
                "subdirectories": sorted(row["subdirectories"]),
                "max_depth": row["max_depth"],
                "lifecycle": dict(sorted(row["lifecycle"].items())),
                "knowledge_class": dict(sorted(row["knowledge_class"].items())),
                "archived_pages": row["archived"],
            }
        )
    sections.sort(key=lambda row: (-row["subtree_pages"], row["name"]))

    titles: dict[str, list[str]] = collections.defaultdict(list)
    directories: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for page in active:
        title = str(page.get("title") or "").strip()
        if title:
            titles[title].append(page["path"])
        directories[_directory(page["path"])].append(page)
        parts = page["path"].split("/")[:-1]
        for index in range(1, len(parts)):
            directories.setdefault("/".join(parts[:index]), [])
    for page in archived:
        parts = page["path"].split("/")[:-1]
        for index in range(1, len(parts) + 1):
            directories.setdefault("/".join(parts[:index]) or "(root)", [])

    link_integrity = analyse_links(active, archived, redirects or {})
    now = now or datetime.now(timezone.utc)
    due_cutoff = now + timedelta(days=30)
    directory_rows: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    for directory, members in directories.items():
        descendants = [
            page for page in active
            if directory == "(root)" or page["path"].startswith(directory + "/")
        ]
        archived_descendants = [
            page for page in archived
            if directory == "(root)" or page["path"].startswith(directory + "/")
        ]
        lifecycle = collections.Counter(
            page.get("lifecycle") or "(missing)" for page in descendants
        )
        knowledge = collections.Counter(
            page.get("knowledge_class") or "(missing)" for page in descendants
        )
        stems: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for page in members:
            match = _STEM_RE.match(posixpath.basename(page["path"]))
            if match:
                stems[match.group(0).lower()].append(page)
        repeated_stems = {
            stem: values for stem, values in stems.items() if len(values) >= 3
        }
        duplicate_here = {
            title: values
            for title, values in titles.items()
            if len(values) > 1 and any(_directory(path) == directory for path in values)
        }
        flags = collections.Counter(
            flag
            for page in descendants
            for flag in review_flags(page, due_cutoff)
        )
        row = {
            "path": directory,
            "direct_pages": len(members),
            "descendant_pages": len(descendants) - len(members),
            "active_pages": len(descendants),
            "archived_pages": len(archived_descendants),
            "max_depth": max((_depth(page["path"]) for page in descendants), default=0),
            "size_bytes": sum(len((page.get("content") or "").encode("utf-8")) for page in descendants),
            "knowledge_class": dict(sorted(knowledge.items())),
            "legacy_lifecycle_signal": dict(sorted(lifecycle.items())),
            "maintenance": dict(sorted(flags.items())),
            "protected": False,
            "protection_basis": [],
        }
        directory_rows.append(row)

        reasons: list[dict[str, Any]] = []
        if len(members) > DIRECT_PAGE_THRESHOLD:
            reasons.append({
                "code": "HIGH_DIRECT_PAGE_COUNT",
                "measured": len(members),
                "threshold": DIRECT_PAGE_THRESHOLD,
                "explanation": (
                    f"{directory} contains {len(members)} direct pages; "
                    f"the review threshold is more than {DIRECT_PAGE_THRESHOLD}."
                ),
            })
        # Database status stays authoritative: these pages are active and declare
        # themselves archived. Only ARCHIVED counts; PAUSED and BACKLOG are open work.
        # Pages directly in this directory only, so each page is reported exactly once.
        declared_archived = sorted(
            (page for page in members if page.get("lifecycle") == "ARCHIVED"),
            key=lambda page: page["path"],
        )
        if declared_archived:
            reasons.append({
                "code": "LIFECYCLE_STATUS_MISMATCH",
                "measured": len(declared_archived),
                "threshold": 1,
                "scored": False,
                "explanation": (
                    f"{len(declared_archived)} of the {len(members)} active page(s) directly "
                    f"in {directory} declare lifecycle ARCHIVED but have status active. "
                    "Status is authoritative. They are counted once, in the page counts; "
                    "this reason adds nothing to the score."
                ),
                "direct_active_pages": len(members),
                "declared_archived_active": len(declared_archived),
                "other_direct_active_pages": len(members) - len(declared_archived),
                "affected_paths": [page["path"] for page in declared_archived],
                "resources": [
                    {
                        "resource_id": page.get("resource_id"),
                        "path": page["path"],
                        "revision": page.get("revision"),
                        "declared_lifecycle": "ARCHIVED",
                        "status": "active",
                    }
                    for page in declared_archived
                ],
                "remediation": {
                    "decision": "contributor judgement; nothing is applied automatically",
                    "outcomes": [
                        {"when": "the page is retired", "operation": "ARCHIVE_PAGE"},
                        {"when": "the page is retained and its declaration is wrong",
                         "operation": "PATCH_TEXT or REPLACE_DOCUMENT"},
                        {"when": "the page is misplaced", "operation": "MOVE_PAGE"},
                    ],
                    "policy": POLICY_REFERENCE,
                },
            })
        if duplicate_here:
            affected = sorted({
                path for values in duplicate_here.values() for path in values
            })
            reasons.append({
                "code": "DUPLICATE_TITLE",
                "measured": len(duplicate_here),
                "threshold": 1,
                "explanation": (
                    f"{len(duplicate_here)} title value(s) occur on multiple pages "
                    f"including pages directly in {directory}."
                ),
                "affected_paths": affected,
            })
        if repeated_stems:
            affected = sorted({
                page["path"] for values in repeated_stems.values() for page in values
            })
            reasons.append({
                "code": "REPEATED_FILENAME_STEM",
                "measured": len(repeated_stems),
                "threshold": 3,
                "explanation": (
                    f"{len(repeated_stems)} filename stem family/families contain "
                    "at least three direct pages."
                ),
                "affected_paths": affected,
            })
        if flags["metadata_review"]:
            reasons.append({
                "code": "MISSING_CLASSIFICATION",
                "measured": flags["metadata_review"],
                "threshold": 1,
                "explanation": (
                    f"{flags['metadata_review']} page(s) are in the authoritative "
                    "metadata-review queue."
                ),
            })
        overdue = flags["verification_due"] + flags["expired"] + flags["outdated"]
        if overdue:
            reasons.append({
                "code": "REVIEW_OVERDUE",
                "measured": overdue,
                "threshold": 1,
                "explanation": (
                    f"{overdue} page(s) are due, expired, or outdated under the "
                    "shared maintenance policy."
                ),
            })
        # When the resolver is suspect its findings are diagnostics, not defects. They
        # stay in the signal for an operator to inspect, but they must not generate
        # reasons or inflate scores — otherwise the guard would announce that the
        # results are untrustworthy and then flood the review queue with them.
        broken_here = 0 if link_integrity["resolver_suspect"] else sum(
            len(entry["links"])
            for entry in link_integrity["broken_pages"]
            if _directory(entry["path"]) == directory
        )
        if broken_here:
            reasons.append({
                "code": "BROKEN_INTERNAL_LINKS",
                "measured": broken_here,
                "threshold": 1,
                "explanation": (
                    f"{broken_here} internal link(s) on pages directly in {directory} "
                    "resolve to no active page, archived page or redirect."
                ),
                "affected_paths": sorted(
                    entry["path"]
                    for entry in link_integrity["broken_pages"]
                    if _directory(entry["path"]) == directory
                ),
            })
        if not descendants and archived_descendants:
            namespace = archive_namespace(directory)
            if namespace is not None:
                # A governed archive namespace behaving as designed: not a finding, but
                # never hidden either.
                exclusions.append({
                    "code": "ARCHIVED_ONLY_SECTION",
                    "path": directory,
                    "basis": "ARCHIVE_NAMESPACE",
                    "namespace": namespace,
                    "archived_pages": len(archived_descendants),
                    "policy": POLICY_REFERENCE,
                })
            else:
                reasons.append({
                    "code": "ARCHIVED_ONLY_SECTION",
                    "measured": len(archived_descendants),
                    "threshold": 1,
                    "explanation": (
                        f"{directory} contains {len(archived_descendants)} archived page(s) "
                        "and no active pages."
                    ),
                })
        if reasons:
            affected_pages = sorted(
                descendants or archived_descendants, key=lambda page: page["path"]
            )
            # Diagnostic reasons (scored: false) never move severity: their pages are
            # already inside the counts that do.
            score = sum(int(reason["measured"]) for reason in reasons if reason.get("scored", True))
            candidates.append({
                "candidate_id": hashlib.sha256(
                    f"{corpus_fingerprint(normalized)}:{directory}".encode()
                ).hexdigest()[:16],
                "path": directory,
                "score": score,
                "severity": "HIGH" if score >= 20 else ("MEDIUM" if score >= 8 else "LOW"),
                "confidence": "DETERMINISTIC",
                "protected": row["protected"],
                "reasons": reasons,
                "evidence_count": len(affected_pages),
                "resources": [
                    {
                        "resource_id": page.get("resource_id"),
                        "path": page["path"],
                        "revision": page.get("revision"),
                    }
                    for page in affected_pages
                ],
            })

    directory_rows.sort(key=lambda row: row["path"])
    exclusions.sort(key=lambda row: row["path"])
    candidates.sort(key=lambda row: (-row["score"], row["path"]))

    duplicate_titles = [
        {"title": title, "paths": sorted(paths)}
        for title, paths in sorted(titles.items())
        if len(paths) > 1
    ]
    missing_lifecycle = sorted(
        page["path"] for page in active if page["lifecycle"] is None
    )
    unknown_lifecycle = sorted(
        page["path"]
        for page in active
        if page["lifecycle"] is not None and page["lifecycle"] not in VALID_LIFECYCLES
    )
    missing_index = sorted(
        directory
        for directory, members in directories.items()
        if directory != "(root)"
        and len(members) >= 3
        and not any(posixpath.basename(page["path"]) == "index.md" for page in members)
    )
    dated_paths = sorted(page["path"] for page in active if _DATE_RE.search(page["path"]))

    return {
        "contract_version": "1",
        "generator_version": GENERATOR_VERSION,
        "fingerprint": corpus_fingerprint(normalized),
        "summary": {
            "active_pages": len(active),
            "archived_pages": len(archived),
            "sections": len(sections),
            "directories": len(directories),
            "classification": {
                "classified": sum(1 for page in active if page.get("knowledge_class")),
                "missing": sum(1 for page in active if not page.get("knowledge_class")),
                "missing_by_section": {
                    row["name"]: row["knowledge_class"].get("(missing)", 0)
                    for row in sections
                    if row["knowledge_class"].get("(missing)", 0)
                },
            },
        },
        "facets": {
            "knowledge_class": sorted({
                str(page["knowledge_class"]) for page in normalized
                if page.get("knowledge_class")
            }),
            "identifier_family": sorted({
                match.group(0).lower()
                for page in normalized
                if (match := _STEM_RE.match(posixpath.basename(page["path"])))
            }),
            "status": sorted({str(page.get("status")) for page in normalized}),
        },
        "sections": sections,
        "directories": directory_rows,
        "review_candidates": candidates,
        "review_contract": {
            "reason_codes": sorted({
                reason["code"] for candidate in candidates for reason in candidate["reasons"]
            }),
            "maintenance_policy": "shared-maintenance-policy-v1",
            "protected_surfaces": [],
            "exclusions": exclusions,
            "archive_namespace_segments": list(ARCHIVE_NAMESPACE_SEGMENTS),
            "legacy_lifecycle_canonical": False,
        },
        "signals": {
            "link_integrity": link_integrity,
            "duplicate_titles": duplicate_titles,
            "missing_lifecycle": missing_lifecycle,
            "unknown_lifecycle": unknown_lifecycle,
            "missing_index": missing_index,
            "dated_paths": dated_paths,
        },
        "pages": [
            {
                "path": page["path"],
                "resource_id": page.get("resource_id"),
                "title": page.get("title"),
                "nav_path": page.get("nav_path"),
                "status": page.get("status"),
                "revision": page.get("revision"),
                "version": page.get("version"),
                "workspace_key": page.get("workspace_key"),
                "publication_state": page.get("publication_state"),
                "knowledge_class": page.get("knowledge_class"),
                "verification_state": page.get("verification_state"),
                "criticality": page.get("criticality"),
                "provenance": page.get("provenance"),
                "review_due_at": page.get("review_due_at"),
                "metadata_review_required": page.get("metadata_review_required"),
                "updated_at": page.get("updated_at"),
                "identifier_family": (
                    match.group(0).lower()
                    if (match := _STEM_RE.match(posixpath.basename(page["path"])))
                    else None
                ),
                "lifecycle": page.get("lifecycle")
                if page.get("status") == "active"
                else "ARCHIVED",
            }
            for page in sorted(normalized, key=lambda item: item["path"])
        ],
        "interpretation": (
            "Structural review signals only. Counts and naming patterns do not establish "
            "documentation quality or authorise mutation without contributor judgement."
        ),
    }
