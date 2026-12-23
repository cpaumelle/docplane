"""#112: archival safety judged on the final candidate corpus (pure, synthetic, no database)."""
from __future__ import annotations

import copy

from app.archive_safety import CONTRACT_VERSION, archive_errors, archive_impact


def page(path, content="# T\n", status="active", rid=None):
    return {"resource_id": rid or f"id-{path}", "path": path, "content": content, "status": status}


def impact(before, after, redirects=None):
    return archive_impact(before, after, redirects or {})


def archive(pages, *paths):
    return [{**p, "status": "archived"} if p["path"] in paths else dict(p) for p in pages]


def refs(result):
    return [(i["source_path"], i["archived_path"]) for i in result["broken_references"]]


BASE = [
    page("ops/old.md"),
    page("ops/index.md", "# Ops\n\n[old](old.md)\n"),
    page("guide/abs.md", "[old](/ops/old/)\n"),
    page("guide/pretty.md", "[old](../ops/old/)\n"),
    page("guide/anchor.md", "[sec](../ops/old.md#section)\n"),
    page("guide/clean.md", "[other](../ops/index.md)\n"),
]


def test_nothing_archived_is_a_no_op_with_stable_shape():
    r = impact(BASE, BASE)
    assert r["contract_version"] == CONTRACT_VERSION == "archive-impact-v1"
    assert r["archived"] == r["restored"] == r["broken_references"] == r["protected_references"] == []
    assert archive_errors(r) == []


def test_relative_absolute_pretty_and_anchor_links_to_an_archived_page_are_all_found():
    r = impact(BASE, archive(BASE, "ops/old.md"))
    assert sorted(refs(r)) == sorted([("guide/abs.md", "ops/old.md"), ("guide/anchor.md", "ops/old.md"),
                                      ("guide/pretty.md", "ops/old.md"), ("ops/index.md", "ops/old.md")])
    assert "guide/clean.md" not in {s for s, _ in refs(r)}
    assert [i["resource_id"] for i in r["archived"]] == ["id-ops/old.md"]
    assert r["archived"][0]["status_before"] == "active" and r["archived"][0]["status_after"] == "archived"


def test_errors_are_actionable_one_per_archived_page_with_sources_ids_and_lines():
    errors = archive_errors(impact(BASE, archive(BASE, "ops/old.md")))
    assert len(errors) == 1 and errors[0]["code"] == "ARCHIVE_BREAKS_ACTIVE_REFERENCES"
    assert errors[0]["archived_path"] == "ops/old.md" and errors[0]["archived_resource_id"] == "id-ops/old.md"
    sources = {(x["source_path"], x["source_resource_id"], x["line"]) for x in errors[0]["references"]}
    assert ("ops/index.md", "id-ops/index.md", 3) in sources
    assert "redirect" in errors[0]["remedy"] and "same change" in errors[0]["remedy"]


def test_same_publication_link_repair_passes():
    after = archive(BASE, "ops/old.md")
    for p in after:
        p["content"] = p["content"].replace("old.md", "index.md").replace("/ops/old/", "/ops/").replace("../ops/old/", "../ops/")
    assert impact(BASE, after)["broken_references"] == []


def test_jointly_archived_source_and_target_pass():
    r = impact(BASE, archive(BASE, "ops/old.md", "ops/index.md", "guide/abs.md", "guide/pretty.md", "guide/anchor.md", "guide/clean.md"))
    assert r["broken_references"] == []
    assert len(r["archived"]) == 6


def test_a_source_archived_but_its_target_kept_is_not_a_finding():
    assert impact(BASE, archive(BASE, "guide/abs.md"))["broken_references"] == []   # nothing links to it


def test_valid_successor_redirect_covers_the_reference_and_is_reported_separately():
    r = impact(BASE, archive(BASE, "ops/old.md"), {"ops/old.md": "ops/index.md"})
    assert r["broken_references"] == [] and len(r["redirect_covered_references"]) == 4
    assert all(i["redirect_to"] == "ops/index.md" for i in r["redirect_covered_references"])


def test_a_redirect_to_a_missing_or_archived_successor_does_not_cover():
    assert impact(BASE, archive(BASE, "ops/old.md"), {"ops/old.md": "ops/gone.md"})["broken_references"]
    both = archive(BASE, "ops/old.md", "ops/index.md")
    assert impact(BASE, both, {"ops/old.md": "ops/index.md"})["redirect_covered_references"] == []


def test_protected_evidence_is_reported_separately_and_never_blocks():
    pages = [
        page("ops/old.md"),
        page("guide/example.md", "Example:\n\n```md\n[old](../ops/old.md)\n```\n\nInline `[old](../ops/old.md)` too.\n\n> [old](../ops/old.md)\n"),
        page("operations/receipts/evidence-2026.md", "[old](../../ops/old.md)\n"),
    ]
    r = impact(pages, archive(pages, "ops/old.md"))
    assert r["broken_references"] == [] and archive_errors(r) == []
    reasons = {(i["source_path"], i["reason"]) for i in r["protected_references"]}
    assert ("guide/example.md", "fenced_code") in reasons and ("guide/example.md", "inline_code") in reasons
    assert ("guide/example.md", "blockquote") in reasons


def test_historical_debt_never_blocks_an_unrelated_change():
    pages = [page("ops/old.md", status="archived"), page("guide/stale.md", "[old](../ops/old.md)\n"), page("guide/other.md")]
    r = impact(pages, archive(pages, "guide/other.md"))
    assert r["broken_references"] == [] and [i["path"] for i in r["archived"]] == ["guide/other.md"]


def test_restore_is_reported_and_creates_no_findings():
    pages = [page("ops/old.md", status="archived"), page("ops/index.md", "[old](old.md)\n")]
    after = [{**pages[0], "status": "active"}, pages[1]]
    r = impact(pages, after)
    assert [i["path"] for i in r["restored"]] == ["ops/old.md"] and r["broken_references"] == [] and r["archived"] == []


def test_archive_then_restore_cycle_returns_to_a_clean_state():
    archived = archive(BASE, "ops/old.md")
    assert impact(BASE, archived)["broken_references"]
    assert impact(archived, BASE)["broken_references"] == [] and impact(archived, BASE)["restored"][0]["path"] == "ops/old.md"


def test_pure_deterministic_and_never_mutates_inputs():
    before, after = copy.deepcopy(BASE), archive(BASE, "ops/old.md")
    snap = copy.deepcopy(after)
    first = impact(before, after)
    assert impact(list(reversed(before)), list(reversed(after))) == first
    assert before == BASE and after == snap
