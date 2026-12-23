"""#113: declared-lifecycle versus status diagnostics, and governed archive namespaces.

Pure model tests over synthetic pages: no database, no network, no content mutation.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import corpus_structure
from app.corpus_structure import (
    ARCHIVE_NAMESPACE_SEGMENTS,
    DIRECT_PAGE_THRESHOLD,
    archive_namespace,
    build,
)

NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)
POLICY = Path(__file__).resolve().parents[2] / "docs" / "architecture" / "KNOWLEDGE_LIFECYCLE_MODEL.md"


def page(path, lifecycle=None, status="active", **overrides):
    content = "# Page\n" if lifecycle is None else f"# Page\n\n**Lifecycle:** {lifecycle}\n"
    value = {
        "resource_id": f"id-{path}", "path": path, "title": path, "nav_path": path,
        "content": content, "revision": f"rev-{path}", "version": 1, "status": status,
        "workspace_key": "reference", "publication_state": "PUBLISHED",
        "knowledge_class": "REFERENCE", "verification_state": "VERIFIED",
        "owner_principal_id": "owner", "review_due_at": NOW + timedelta(days=90),
        "criticality": "NORMAL", "metadata_review_required": False,
        "provenance": "AUTHORED", "updated_at": NOW,
    }
    value.update(overrides)
    return value


def candidate(model, path):
    return next((row for row in model["review_candidates"] if row["path"] == path), None)


def reason(model, path, code):
    row = candidate(model, path)
    return next((r for r in (row["reasons"] if row else []) if r["code"] == code), None)


def codes(model, path):
    row = candidate(model, path)
    return {r["code"] for r in row["reasons"]} if row else set()


def spread(directory, count, archived_declared, lifecycle="ARCHIVED"):
    return [
        page(f"{directory}/p{index:02d}.md", lifecycle if index < archived_declared else "ACTIVE")
        for index in range(count)
    ]


# --- LIFECYCLE_STATUS_MISMATCH -------------------------------------------------

def test_active_page_declaring_archived_is_reported_with_identity_and_remediation():
    pages = [page("operations/a.md", "ARCHIVED"), page("operations/b.md", "ACTIVE")]
    item = reason(build(pages, now=NOW), "operations", "LIFECYCLE_STATUS_MISMATCH")
    assert item is not None
    assert item["measured"] == 1 and item["declared_archived_active"] == 1
    assert item["direct_active_pages"] == 2 and item["other_direct_active_pages"] == 1
    assert item["affected_paths"] == ["operations/a.md"]
    assert item["resources"] == [{
        "resource_id": "id-operations/a.md", "path": "operations/a.md",
        "revision": "rev-operations/a.md", "declared_lifecycle": "ARCHIVED", "status": "active",
    }]
    operations = {outcome["operation"] for outcome in item["remediation"]["outcomes"]}
    assert operations == {"ARCHIVE_PAGE", "PATCH_TEXT or REPLACE_DOCUMENT", "MOVE_PAGE"}
    assert "nothing is applied automatically" in item["remediation"]["decision"]
    assert item["remediation"]["policy"] == "docs/architecture/KNOWLEDGE_LIFECYCLE_MODEL.md"
    assert item["scored"] is False
    json.dumps(item)  # the envelope must stay serialisable


def test_paused_and_backlog_are_open_work_not_archived():
    pages = [page("ops/a.md", "PAUSED"), page("ops/b.md", "BACKLOG"), page("ops/c.md", "ACTIVE"),
             page("ops/d.md", "REFERENCE"), page("ops/e.md", "OPERATION"), page("ops/f.md")]
    model = build(pages, now=NOW)
    assert reason(model, "ops", "LIFECYCLE_STATUS_MISMATCH") is None


def test_parser_forms_are_the_existing_ones_case_insensitive_and_comment_token():
    pages = [
        page("ops/a.md", "Archived"),
        page("ops/b.md", content="# B\n\n<!-- lifecycle: archived -->\n"),
        page("ops/c.md", content="# C\n\nprose mentioning archived content\n"),
    ]
    item = reason(build(pages, now=NOW), "ops", "LIFECYCLE_STATUS_MISMATCH")
    assert item["affected_paths"] == ["ops/a.md", "ops/b.md"]


def test_database_status_is_authoritative_archived_pages_are_never_mismatches():
    pages = [page("ops/a.md", "ARCHIVED", status="archived"), page("ops/b.md", "ACTIVE")]
    model = build(pages, now=NOW)
    assert reason(model, "ops", "LIFECYCLE_STATUS_MISMATCH") is None
    by_path = {row["path"]: row for row in model["pages"]}
    assert by_path["ops/a.md"]["status"] == "archived"  # reported status is the database's, unchanged


def test_each_page_is_reported_once_in_its_own_directory_not_in_ancestors():
    pages = [page("ops/top.md", "ARCHIVED"), page("ops/sub/leaf.md", "ARCHIVED"),
             page("ops/sub/deep/x.md", "ARCHIVED"), page("ops/sub/other.md", "ACTIVE")]
    model = build(pages, now=NOW)
    reported = []
    for row in model["review_candidates"]:
        for item in row["reasons"]:
            if item["code"] == "LIFECYCLE_STATUS_MISMATCH":
                reported += item["affected_paths"]
                assert row["path"] == "/".join(item["affected_paths"][0].split("/")[:-1])
    assert sorted(reported) == ["ops/sub/deep/x.md", "ops/sub/leaf.md", "ops/top.md"]


def test_mismatches_are_not_double_counted_in_severity():
    declared = spread("operations", 30, archived_declared=28)
    clean = spread("operations", 30, archived_declared=0)
    with_mismatch = candidate(build(declared, now=NOW), "operations")
    baseline = candidate(build(clean, now=NOW), "operations")
    assert with_mismatch["score"] == baseline["score"] == 30      # the direct page count, once
    assert with_mismatch["severity"] == baseline["severity"] == "HIGH"
    both = {r["code"]: r for r in with_mismatch["reasons"]}
    assert both["HIGH_DIRECT_PAGE_COUNT"]["measured"] == 30        # not removed, not reweighted
    assert both["HIGH_DIRECT_PAGE_COUNT"]["threshold"] == DIRECT_PAGE_THRESHOLD == 10
    assert both["LIFECYCLE_STATUS_MISMATCH"]["measured"] == 28     # both numbers visible
    assert both["LIFECYCLE_STATUS_MISMATCH"]["other_direct_active_pages"] == 2


def test_a_small_directory_with_mismatches_is_visible_but_cannot_raise_severity():
    model = build(spread("ops", 4, archived_declared=3), now=NOW)
    row = candidate(model, "ops")
    assert row is not None and codes(model, "ops") == {"LIFECYCLE_STATUS_MISMATCH"}
    assert row["score"] == 0 and row["severity"] == "LOW"


def test_directories_without_mismatches_are_unchanged():
    base = spread("reference", 12, 0) + [page("other/a.md", "ACTIVE"), page("other/b.md", "ACTIVE")]
    mixed = base + spread("operations", 6, 5)
    before = build(base, now=NOW)
    after = build(mixed, now=NOW)
    for path in ("reference", "other"):
        # candidate_id is derived from the whole-corpus fingerprint by design, so it moves
        # whenever any page is added; everything else about the candidate must be identical.
        same = lambda model: {k: v for k, v in (candidate(model, path) or {}).items() if k != "candidate_id"}
        assert same(after) == same(before)
    assert [r["code"] for r in candidate(before, "reference")["reasons"]] == ["HIGH_DIRECT_PAGE_COUNT"]
    assert candidate(before, "reference")["score"] == 12
    assert corpus_structure.DIRECT_PAGE_THRESHOLD == 10


def test_lifecycle_remains_a_legacy_signal_and_output_is_deterministic():
    pages = spread("operations", 12, 5)
    first, second = build(copy.deepcopy(pages), now=NOW), build(list(reversed(copy.deepcopy(pages))), now=NOW)
    assert first == second
    assert first["review_contract"]["legacy_lifecycle_canonical"] is False
    assert first["fingerprint"] == build(pages, now=NOW)["fingerprint"]


# --- governed archive namespaces -------------------------------------------------

def test_namespace_rule_is_an_exact_path_segment_at_any_depth():
    assert ARCHIVE_NAMESPACE_SEGMENTS == ("archive",)
    assert archive_namespace("archive") == "archive"
    assert archive_namespace("archive/plans") == "archive"
    assert archive_namespace("network/fabric-v2/archive") == "network/fabric-v2/archive"
    assert archive_namespace("network/fabric-v2/archive/old") == "network/fabric-v2/archive"
    for not_governed in ("archives", "archive-old", "old-archive", "reports/archived", "test",
                         "operations", "(root)", "operations/archivist"):
        assert archive_namespace(not_governed) is None, not_governed


def test_governed_archive_namespace_is_not_a_finding_but_stays_visible():
    pages = [page("archive/a.md", status="archived"), page("archive/plans/p.md", status="archived"),
             page("network/fabric-v2/archive/x.md", status="archived"), page("network/fabric-v2/live.md")]
    model = build(pages, now=NOW)
    for path in ("archive", "archive/plans", "network/fabric-v2/archive"):
        assert "ARCHIVED_ONLY_SECTION" not in codes(model, path), path
    listed = {row["path"]: row for row in model["review_contract"]["exclusions"]}
    assert set(listed) == {"archive", "archive/plans", "network/fabric-v2/archive"}
    assert listed["archive/plans"] == {
        "code": "ARCHIVED_ONLY_SECTION", "path": "archive/plans", "basis": "ARCHIVE_NAMESPACE",
        "namespace": "archive", "archived_pages": 1,
        "policy": "docs/architecture/KNOWLEDGE_LIFECYCLE_MODEL.md",
    }
    assert [row["path"] for row in model["review_contract"]["exclusions"]] == sorted(listed)
    assert model["review_contract"]["archive_namespace_segments"] == ["archive"]


def test_ordinary_directories_that_emptied_out_still_get_the_finding():
    pages = [page("runbooks/a.md", status="archived"), page("test/b.md", status="archived"),
             page("archives/c.md", status="archived"), page("reports/archive-old/d.md", status="archived"),
             page("live/keep.md")]
    model = build(pages, now=NOW)
    for path in ("runbooks", "test", "archives", "reports/archive-old"):
        assert "ARCHIVED_ONLY_SECTION" in codes(model, path), path
    assert model["review_contract"]["exclusions"] == []


def test_a_live_page_inside_an_archive_namespace_is_not_hidden_or_excused():
    pages = [page("archive/old.md", status="archived"), page("archive/surprise.md", "ACTIVE")]
    model = build(pages, now=NOW)
    assert model["review_contract"]["exclusions"] == []        # nothing was excused: the directory has an active page
    assert "ARCHIVED_ONLY_SECTION" not in codes(model, "archive")


def test_archive_namespace_pages_declaring_archived_while_active_are_still_mismatches():
    pages = [page("archive/a.md", "ARCHIVED"), page("archive/b.md", status="archived")]
    assert reason(build(pages, now=NOW), "archive", "LIFECYCLE_STATUS_MISMATCH") is not None


# --- the policy is defined before, and agrees with, the implementation --------------

def test_the_policy_documentation_defines_what_the_code_implements():
    text = POLICY.read_text()
    assert "LIFECYCLE_STATUS_MISMATCH" in text and "ARCHIVED_ONLY_SECTION" in text
    assert "ARCHIVE_NAMESPACE_SEGMENTS" in text
    for segment in ARCHIVE_NAMESPACE_SEGMENTS:
        assert f"`{segment}`" in text
    assert re.search(r"PAUSED.*BACKLOG", text, re.S)
    assert "threshold of 10" in text
    assert corpus_structure.POLICY_REFERENCE == "docs/architecture/KNOWLEDGE_LIFECYCLE_MODEL.md"
    assert (POLICY.parents[2] / corpus_structure.POLICY_REFERENCE).is_file()


def test_the_model_never_mutates_its_input():
    pages = spread("operations", 12, 5) + [page("archive/a.md", status="archived")]
    snapshot = copy.deepcopy(pages)
    build(pages, now=NOW)
    assert pages == snapshot
